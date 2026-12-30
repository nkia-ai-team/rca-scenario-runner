"""v3 continuous-cycle state machine tests (CYCLE_MODE).

These exercise the cycle-only path added on top of the v2 live queue; the v2
suite in test_live_queue.py proves the default (CYCLE_MODE off) behaviour is
untouched.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from app.live_queue import ARCHIVE_STATE_CHECK_NAME, DOMAIN_PODS_CHECK_NAME, LiveScenarioQueue
from app.models import RunInfo


NOW = datetime(2026, 7, 16, 8, 0, tzinfo=timezone.utc)
CYCLE_IDS = ("F01-R", "F01-H")


class Clock:
    def __init__(self) -> None:
        self.value = NOW

    def now(self) -> datetime:
        return self.value


class Coordinator:
    def __init__(self) -> None:
        self.active_lease = None
        self.dirty_run = None

    def snapshot(self):
        return SimpleNamespace(active_lease=self.active_lease, dirty_run=self.dirty_run)


class Scheduler:
    def __init__(self) -> None:
        self.jobs: dict[str, object] = {}
        self.invoker = SimpleNamespace(capture_script=Path("/unused"))

    def snapshot(self):
        return SimpleNamespace(jobs=self.jobs)

    def rearm(self, run_id: str):
        # Mirrors CaptureScheduler.rearm: only the attempt bookkeeping changes.
        self.rearmed = [*getattr(self, "rearmed", []), run_id]
        job = self.jobs[run_id]
        if job.status != "failed":
            raise RuntimeError("only a failed capture job can be re-armed")
        job.status, job.failure = "pending", None
        return job


class Runner:
    def __init__(self, root: Path, coordinator: Coordinator, scheduler: Scheduler) -> None:
        self.coordinator = coordinator
        self.capture_scheduler = scheduler
        self.artifact_store = SimpleNamespace(root=root)
        self.dispatcher_path = Path("/unused/dispatcher")
        self.catalog_path = Path("/unused/catalog")
        self.scenario_metadata_path = root.parent / "scenario-metadata.json"
        self.is_busy = False
        self.current = None
        self.started: list[tuple[str, str]] = []

    async def start(self, *, scenario_id: str, mode: str, skip_isolation_checks: bool = False):
        self.started.append((scenario_id, mode))
        self.skip_isolation_checks_seen = skip_isolation_checks
        self.current = RunInfo(
            run_id=f"run-{scenario_id}-{len(self.started)}",
            scenario_id=scenario_id,
            mode="run",
            status="running",
            started_at=NOW,
        )
        return self.current

    def get_current(self):
        return self.current

    def ensure_capture_worker(self) -> None:
        pass


def make_cycle_queue(tmp_path: Path, *, cycle_ids=CYCLE_IDS, health_probe=None, **extra):
    clock = Clock()
    coordinator = Coordinator()
    scheduler = Scheduler()
    runner = Runner(tmp_path / "runs", coordinator, scheduler)
    proof = tmp_path / "proof"
    proof.write_text("ready", encoding="utf-8")
    metadata = {
        "title": "Scenario title",
        "description": "AI-authored scenario description.",
        "cause": "Scenario cause",
        "injection_summary": "Scenario injection summary.",
        "user_impact": "Scenario user impact.",
        "distinguishing_evidence": "Scenario distinguishing evidence.",
        # U7: decoys are drawn only for a scenario with a domain (review2 M3).
        "domain": "commerce",
    }
    runner.scenario_metadata_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "scenarios": {sid: metadata for sid in cycle_ids},
            }
        ),
        encoding="utf-8",
    )
    queue = LiveScenarioQueue(
        runner,  # type: ignore[arg-type]
        tmp_path / "live-queue.json",
        clock=clock,
        required_paths={"proof": proof},
        required_env=(),
        cycle_mode=True,
        cycle_scenario_ids=tuple(cycle_ids),
        cycle_health_probe=health_probe,
        **extra,
    )
    queue.ensure_worker = lambda: None  # type: ignore[method-assign]
    queue._controller_evidence_error = lambda _: None  # type: ignore[method-assign]
    return queue, runner, coordinator, scheduler, clock


def test_cycle_covers_the_same_approved_catalogue_as_the_v2_queue(tmp_path: Path) -> None:
    """One approved list, both queues.

    The cycle order used to be a hardcoded tuple of the first seven v3 subjects.
    The registry grew to 44 and nothing reconciled the two, so a v3 capture of
    "the catalogue" would have run seven, reported success, and left 37 out with
    no signal that anything was missing. Promotion must reach both queues.
    """
    queue, _, _, _, _ = make_cycle_queue(tmp_path, cycle_ids=())

    assert queue._cycle_contract()[0] == queue._queue_contract()[0]


def test_cycle_subset_must_come_from_the_approved_list(tmp_path: Path) -> None:
    """A typo in CYCLE_SCENARIOS must refuse, not capture something unasked for."""
    queue, _, _, _, _ = make_cycle_queue(tmp_path, cycle_ids=("F01-R", "F01-TYPO"))

    with pytest.raises(RuntimeError, match="not in the approved list"):
        queue._cycle_contract()

    approved = queue._queue_contract()[0]
    (tmp_path / "subset").mkdir()
    narrowed, _ = make_cycle_queue(tmp_path / "subset", cycle_ids=(approved[1],))[
        0
    ]._cycle_contract()
    assert narrowed == [approved[1]]


@pytest.mark.asyncio
async def test_start_narrows_one_cycle_queue_to_the_requested_scenarios(tmp_path: Path) -> None:
    """The operation harness starts one candidate at a time without restarting the
    container (CYCLE_SCENARIOS is fixed at boot). The request narrows only that
    queue and still refuses ids outside the approved list."""
    approved = make_cycle_queue(tmp_path, cycle_ids=())[0]._queue_contract()[0]
    (tmp_path / "q").mkdir()
    configured = (approved[0], approved[1])
    queue, _, _, _, _ = make_cycle_queue(tmp_path / "q", cycle_ids=configured)

    with pytest.raises(RuntimeError, match="not in the approved list"):
        await queue.start(scenario_ids=["F01-TYPO"])
    with pytest.raises(RuntimeError, match="at least one"):
        await queue.start(scenario_ids=[])

    state = await queue.start(scenario_ids=[approved[1]])

    assert state.scenario_ids == [approved[1]]
    assert state.queue_id.startswith("cycle-1-")
    assert queue._cycle_contract()[0] == list(configured)  # the configured default is untouched


async def _advance_to_injection(queue, runner, clock, *, scenario_id, start=True):
    """start -> cycle_reset -> cycle_normal -> cycle_buffer -> running."""
    if start:
        await queue.start()
    state = await queue.tick()  # cycle_reset -> cycle_normal
    assert state.phase == "cycle_normal"
    assert state.current_scenario_id == scenario_id
    clock.value = state_expected(state)  # normal end (=cycle_start + 2h)
    state = await queue.tick()  # -> cycle_buffer
    assert state.phase == "cycle_buffer"
    clock.value = state_expected(state)  # buffer end
    state = await queue.tick()  # -> running (injection)
    assert state.phase == "running"
    assert runner.started[-1] == (scenario_id, "run")
    return state


def state_expected(state):
    return datetime.strptime(state.expected_transition_at, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc
    )


def _complete_injection(runner, scheduler, clock, run_id, *, t1, t2):
    runner.current = runner.current.model_copy(
        update={"status": "succeeded", "finished_at": clock.now(), "exit_code": 0}
    )
    scheduler.jobs[run_id] = SimpleNamespace(status="pending", t1=t1, t2=t2, failure=None)


@pytest.mark.asyncio
async def test_cycle_full_flow_reaches_capture_and_starts_next_cycle(tmp_path: Path) -> None:
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)

    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")

    state = await queue.tick()  # running -> cycle_cooldown
    assert state.phase == "cycle_cooldown"
    assert state.expected_transition_at == "2026-07-16T10:45:00Z"  # t2 + 30m
    # phases.json must exist at cooldown ENTRY (t2), before the capture job fires
    # at t2 + POST_WINDOW (20m) — a cooldown-end write (t2+30m) would land after
    # the invoker built its args when cooldown (30m) > POST_WINDOW. Regression:
    # 2026-07-25 production run F01-H aborted with --topology-bundle but no
    # --phases-json because phases.json was written 10m too late.
    assert (runner.artifact_store.root / run_id / "phases.json").is_file()

    clock.value = state_expected(state)
    state = await queue.tick()  # cooldown -> waiting_capture
    assert state.phase == "waiting_capture"
    assert (runner.artifact_store.root / run_id / "phases.json").is_file()

    scheduler.jobs[run_id].status = "completed"
    capture = runner.artifact_store.root / run_id / "capture-complete.json"
    capture.write_text("{}\n", encoding="utf-8")
    state = await queue.tick()  # capture done -> next cycle_reset
    assert state.phase == "cycle_reset"
    assert state.next_index == 1
    assert state.completed_run_ids == [run_id]
    assert state.first_gate_passed is True

    # second (final) scenario completes the queue (no re-start; queue is active)
    state = await _advance_to_injection(
        queue, runner, clock, scenario_id="F01-H", start=False
    )
    run_id2 = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id2,
                        t1="2026-07-16T12:20:00Z", t2="2026-07-16T12:25:00Z")
    state = await queue.tick()  # -> cooldown
    clock.value = state_expected(state)
    state = await queue.tick()  # -> waiting_capture
    scheduler.jobs[run_id2].status = "completed"
    (runner.artifact_store.root / run_id2 / "capture-complete.json").write_text(
        "{}\n", encoding="utf-8"
    )
    state = await queue.tick()  # -> completed
    assert state.phase == "completed"
    assert state.next_index == 2


@pytest.mark.asyncio
async def test_phases_json_records_actual_cycle_timeline(tmp_path: Path) -> None:
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()  # -> cooldown
    clock.value = state_expected(state)
    await queue.tick()  # -> waiting_capture, writes phases.json

    doc = json.loads((runner.artifact_store.root / run_id / "phases.json").read_text())
    assert doc["schema_version"] == "2.0"
    assert doc["timeline"] == "continuous"
    assert doc["capture_start"] == "2026-07-16T08:00:00Z"      # cycle start
    assert doc["capture_end"] == "2026-07-16T10:45:00Z"        # t2 + 30m
    phases = {p["phase"]: p for p in doc["phases"]}
    assert phases["trainer_reset"]["at"] == "2026-07-16T08:00:00Z"
    # G2META (Q19 A, B): the golden stream and 21-day window fields are always
    # present; with golden reset off no observer was rebooted, so all are null.
    assert phases["trainer_reset"] == {
        "phase": "trainer_reset",
        "at": "2026-07-16T08:00:00Z",
        "golden_id": None,
        "golden_sha256": None,
        "golden_stream_generation": None,
        "golden_stream_boot_load_until": None,
        "golden_stream_valid": None,
        "golden_stream_periodic_count": None,
        "observer_band_strategy": None,
        "seasonal_window": None,
    }
    assert phases["normal"] == {
        "phase": "normal", "start": "2026-07-16T08:00:00Z", "end": "2026-07-16T10:00:00Z",
    }
    assert phases["buffer"] == {
        "phase": "buffer", "start": "2026-07-16T10:00:00Z", "end": "2026-07-16T10:10:00Z",
    }
    assert phases["injection"] == {
        "phase": "injection", "start": "2026-07-16T10:10:00Z", "end": "2026-07-16T10:15:00Z",
    }
    assert phases["cooldown"] == {
        "phase": "cooldown", "start": "2026-07-16T10:15:00Z", "end": "2026-07-16T10:45:00Z",
    }


@pytest.mark.asyncio
async def test_restart_resumes_normal_remaining_time_after_process_restart(tmp_path: Path) -> None:
    queue, runner, coordinator, scheduler, clock = make_cycle_queue(tmp_path)
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    assert state.phase == "cycle_normal"
    assert state.expected_transition_at == "2026-07-16T10:00:00Z"

    # A fresh queue instance (runner process restart) reads persisted state.
    restored = LiveScenarioQueue(
        runner,  # type: ignore[arg-type]
        queue.state_path,
        clock=clock,
        required_paths={},
        required_env=(),
        cycle_mode=True,
        cycle_scenario_ids=CYCLE_IDS,
    )
    restored._controller_evidence_error = lambda _: None  # type: ignore[method-assign]
    assert restored.snapshot().phase == "cycle_normal"

    clock.value = datetime(2026, 7, 16, 9, 59, tzinfo=timezone.utc)
    assert (await restored.tick()).phase == "cycle_normal"  # remaining time honoured
    clock.value = datetime(2026, 7, 16, 10, 0, tzinfo=timezone.utc)
    assert (await restored.tick()).phase == "cycle_buffer"


@pytest.mark.asyncio
async def test_normal_health_failure_restarts_cycle(tmp_path: Path) -> None:
    failures = {"n": 0}

    def probe():
        failures["n"] += 1
        return "observer down" if failures["n"] == 1 else None

    queue, runner, _, _, clock = make_cycle_queue(tmp_path, health_probe=probe)
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    assert state.phase == "cycle_normal"

    state = await queue.tick()  # health probe fails -> restart cycle
    assert state.phase == "cycle_reset"
    assert state.cycle_restart_counts == {"F01-R": 1}
    assert "observer down" in state.reason
    assert state.cycle_started_at is None

    state = await queue.tick()  # reset -> normal (probe now healthy)
    assert state.phase == "cycle_normal"


@pytest.mark.asyncio
async def test_cycle_restart_budget_exhaustion_pauses(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path, health_probe=lambda: "always sick")
    await queue.start()
    await queue.tick()  # -> cycle_normal
    state = await queue.tick()  # restart 1
    assert state.cycle_restart_counts == {"F01-R": 1}
    await queue.tick()  # reset -> normal
    state = await queue.tick()  # restart 2
    assert state.cycle_restart_counts == {"F01-R": 2}
    await queue.tick()  # reset -> normal
    state = await queue.tick()  # restart 3 == over budget -> pause
    assert state.phase == "paused"
    assert "restart budget exhausted" in state.reason
    assert state.cycle_restart_counts == {"F01-R": 2}


class FakeRestoreRunner:
    def __init__(self, restore_stdout: str = "") -> None:
        self.remotes: list[str] = []
        self.restore_stdout = restore_stdout

    def __call__(self, cmd, **kwargs):
        self.remotes.append(cmd[-1])
        stdout = self.restore_stdout if "--golden-root" in cmd[-1] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout, "")


GOLDEN_SHA = "0123456789abcdef" * 4


@pytest.mark.asyncio
async def test_trainer_reset_thaw_freeze_thaw_ordering_when_golden_enabled(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("MODEL_SNAPSHOT_SSH_TARGET", "ydkim@192.168.230.119")
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    restore = FakeRestoreRunner()
    ssh_key = queue.state_path.parent / "ssh_key"
    ssh_key.write_text("key", encoding="utf-8")
    queue.golden_reset_enabled = True
    queue.restore_retry_delay_sec = 0
    queue._restore_runner = restore  # type: ignore[assignment]
    queue.required_paths["ssh_key"] = ssh_key

    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()  # -> cooldown
    clock.value = state_expected(state)
    state = await queue.tick()  # -> waiting_capture
    scheduler.jobs[run_id].status = "completed"
    (runner.artifact_store.root / run_id / "capture-complete.json").write_text(
        "{}\n", encoding="utf-8"
    )
    await queue.tick()  # capture done -> thaw + next reset

    kinds = []
    for remote in restore.remotes:
        if "--golden-root" in remote:
            kinds.append("restore")
        elif "--freeze" in remote:
            kinds.append("freeze")
        elif "--thaw" in remote:
            kinds.append("thaw")
    # reset restores golden then thaws for the 2h lead-in; buffer freezes;
    # capture-complete thaws again.
    assert kinds[:4] == ["restore", "thaw", "freeze", "thaw"]


@pytest.mark.asyncio
async def test_phases_json_carries_golden_sha256_from_restore_result(
    tmp_path: Path, monkeypatch
) -> None:
    """R2: the restore result's golden_sha256 reaches phases.json trainer_reset,
    which the capture copies verbatim into the recording meta."""
    monkeypatch.setenv("MODEL_SNAPSHOT_SSH_TARGET", "ydkim@192.168.230.119")
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    restore = FakeRestoreRunner(
        json.dumps(
            {
                "action": "restore-golden",
                "status": "ok",
                "golden_dir": "/data/eval-cases/goldens/golden-0900",
                "golden_sha256": GOLDEN_SHA,
            }
        )
    )
    ssh_key = queue.state_path.parent / "ssh_key"
    ssh_key.write_text("key", encoding="utf-8")
    queue.golden_reset_enabled = True
    queue.restore_retry_delay_sec = 0
    queue._restore_runner = restore  # type: ignore[assignment]
    queue.required_paths["ssh_key"] = ssh_key

    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    assert state.cycle_golden_id == "golden-0900"
    assert state.cycle_golden_sha256 == GOLDEN_SHA
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()  # -> cooldown, writes phases.json

    doc = json.loads((runner.artifact_store.root / run_id / "phases.json").read_text())
    reset = next(p for p in doc["phases"] if p["phase"] == "trainer_reset")
    seasonal = reset.pop("seasonal_window")
    assert reset == {
        "phase": "trainer_reset",
        "at": "2026-07-16T08:00:00Z",
        "golden_id": "golden-0900",
        "golden_sha256": GOLDEN_SHA,
        # A restore result without the G2META stream fields leaves them unknown.
        "golden_stream_generation": None,
        "golden_stream_boot_load_until": None,
        "golden_stream_valid": None,
        "golden_stream_periodic_count": None,
        "observer_band_strategy": {"value": None, "source": "unknown", "coverage_overrides": None,
                                   "sources": None},
    }
    assert seasonal["status"] == "ok" and seasonal["end"] == "2026-07-16T08:00:00Z"
    assert seasonal["judgement"] == {
        "relevant": None, "reason": "모름(밴드 전략, 주기 프로필 수, 시리즈별 덮어쓰기 수)"}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"golden_dir": "/g/golden-0900", "golden_sha256": GOLDEN_SHA},
         {"id": "golden-0900", "sha256": GOLDEN_SHA}),
        # restore script that predates the digest
        ({"golden_dir": "/g/golden-0900"}, {"id": "golden-0900", "sha256": None}),
        # not a sha256 hex digest
        ({"golden_dir": "/g/golden-0900", "golden_sha256": "abc"},
         {"id": "golden-0900", "sha256": None}),
        ({"golden_dir": "/g/golden-0900", "golden_sha256": GOLDEN_SHA.upper()},
         {"id": "golden-0900", "sha256": None}),
        ({"golden_dir": "/g/golden-0900", "golden_sha256": 123},
         {"id": "golden-0900", "sha256": None}),
    ],
)
def test_parse_golden_result_reads_golden_sha256(payload, expected) -> None:
    result = subprocess.CompletedProcess(["ssh"], 0, json.dumps(payload), "")
    assert LiveScenarioQueue._parse_golden_result(result) == expected


def test_parse_golden_result_tolerates_non_object_stdout() -> None:
    result = subprocess.CompletedProcess(["ssh"], 0, "[]", "")
    assert LiveScenarioQueue._parse_golden_result(result) is None


# ---- G2META (Q19 A, B): golden stream validity and the 21-day seasonal window ----


NO_BAND_OVERRIDE = {"detection_policy": None, "model_binding": False, "artifact_uri": None,
                    "artifact_checksum": None, "coverage_overrides": 0}


def _g2meta_queue(tmp_path: Path, monkeypatch, restore_payload: dict):
    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MODEL_SNAPSHOT_SSH_TARGET", "ydkim@192.168.230.119")
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    restore = FakeRestoreRunner(json.dumps({
        "action": "restore-golden", "status": "ok",
        "golden_dir": "/data/eval-cases/goldens/2026-11-12T164709Z", "golden_sha256": GOLDEN_SHA,
        **restore_payload,
    }))
    ssh_key = queue.state_path.parent / "ssh_key"
    ssh_key.write_text("key", encoding="utf-8")
    queue.golden_reset_enabled = True
    queue.restore_retry_delay_sec = 0
    queue._restore_runner = restore  # type: ignore[assignment]
    queue.required_paths["ssh_key"] = ssh_key
    ledger = tmp_path / "observation-outages.json"
    ledger.write_text(json.dumps({"outages": [{
        "id": "observer-stop", "start": "2026-07-12T03:30:00Z", "end": "2026-07-13T05:20:00Z",
        "source": "test ledger"}]}), encoding="utf-8")
    queue.observation_outages_path = ledger
    root = runner.artifact_store.root
    # A week earlier, same Thursday 10 UTC cell as this cycle's injection.
    for name, t1, t2 in (
        ("F72-R-run-aaaa0001", "2026-07-09T10:05:00Z", "2026-07-09T10:40:00Z"),
        # Older than 21 days before the restore: outside the window.
        ("F63-R-run-aaaa0002", "2026-06-20T10:05:00Z", "2026-06-20T10:30:00Z"),
    ):
        (root / name).mkdir(parents=True)
        (root / name / "result.json").write_text(json.dumps({"t1": t1, "t2": t2}), encoding="utf-8")
    return queue, runner, scheduler, clock


async def _g2meta_phases(queue, runner, scheduler, clock, *, t1, t2):
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id, t1=t1, t2=t2)
    await queue.tick()  # -> cooldown, writes phases.json
    doc = json.loads((runner.artifact_store.root / run_id / "phases.json").read_text())
    return state, next(p for p in doc["phases"] if p["phase"] == "trainer_reset")


@pytest.mark.asyncio
async def test_phases_json_records_golden_stream_validity_and_the_21_day_window(
    tmp_path: Path, monkeypatch
) -> None:
    queue, runner, scheduler, clock = _g2meta_queue(tmp_path, monkeypatch, {
        "restored_at": "2026-07-16T08:01:00Z",
        "golden_stream_generation": 1985,
        "golden_stream_boot_load_until": "2026-07-20T16:24:00Z",
        "golden_stream_periodic_count": 0,
        "observer_band_sources": NO_BAND_OVERRIDE,
    })
    state, reset = await _g2meta_phases(queue, runner, scheduler, clock,
                                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    band = {"value": "auto_single", "source": "code_default", "coverage_overrides": 0,
            "sources": NO_BAND_OVERRIDE}
    assert state.cycle_golden_stream == {
        "generation": 1985, "boot_load_until": "2026-07-20T16:24:00Z",
        "restored_at": "2026-07-16T08:01:00Z", "valid": True,
        "periodic_count": 0, "band_strategy": band,
    }
    assert reset["golden_stream_periodic_count"] == 0
    assert reset["observer_band_strategy"] == band
    # auto_single with no trainer periodic profile: the cells cannot reach judgement.
    assert reset["seasonal_window"]["judgement"] == {"relevant": False, "reason": "주기 프로필 0, auto_single"}
    assert reset["golden_id"] == "2026-11-12T164709Z"
    assert reset["golden_stream_generation"] == 1985
    assert reset["golden_stream_boot_load_until"] == "2026-07-20T16:24:00Z"
    assert reset["golden_stream_valid"] is True
    window = reset["seasonal_window"]
    # The window ends at the restore the result reports, not the queue clock.
    assert (window["status"], window["days"], window["start"], window["end"]) == (
        "ok", 21, "2026-06-25T08:01:00Z", "2026-07-16T08:01:00Z")
    thu, sun, mon = 4 * 24, 0, 24
    assert window["injection_cells"] == [{"cell": thu + 10, "kst": "목 19시", "runs": ["F72-R-run-aaaa0001"]}]
    assert [c["cell"] for c in window["outage_cells"]] == [sun + 3, sun + 4, mon + 5, mon + 6]
    assert [r["run_id"] for r in window["runs_counted"]] == ["F72-R-run-aaaa0001"]
    assert window["sources"]["outages_status"] == "ok"
    assert window["this_injection_cells"] == [{"cell": thu + 10, "kst": "목 19시"}]
    assert window["overlap"] is True
    assert window["overlap_cells"] == [{"cell": thu + 10, "kst": "목 19시"}]


@pytest.mark.asyncio
async def test_a_hand_written_testbed_fault_marks_only_the_scenarios_on_its_path(
    tmp_path: Path, monkeypatch
) -> None:
    """v4 ORAFIX (Q25 answer 3): a fault outside the runner, written in the same ledger with its
    path (scope). The window lists its cells with the hand-written records (origins); the overlap
    counts them only for a scenario whose domain or answer-key services are on that path."""
    payload = {"restored_at": "2026-07-16T08:01:00Z", "golden_stream_generation": 1985,
               "golden_stream_boot_load_until": "2026-07-20T16:24:00Z", "golden_stream_periodic_count": 0,
               "observer_band_sources": NO_BAND_OVERRIDE}
    fault = {"id": "bank-stall", "kind": "testbed_fault", "target": "bank db",
             "start": "2026-07-09T10:20:00Z", "end": "2026-07-09T12:00:00Z",
             "scope": {"domains": ["core-banking"], "services": ["commerce-payment"]}, "source": "test"}
    t1, t2 = "2026-07-16T11:10:00Z", "2026-07-16T11:15:00Z"
    thu = 4 * 24
    for case, entry, expected in (
        ("other path", {"domain": "commerce", "scoring": {"accept": ["commerce-postgres"]}}, None),
        ("payment path", {"domain": "commerce", "scoring": {"partial": ["commerce-payment"]}},
         "service commerce-payment"),
        ("bank", {"domain": "core-banking"}, "domain core-banking"),
    ):
        base = tmp_path / case.replace(" ", "-")
        queue, runner, scheduler, clock = _g2meta_queue(base, monkeypatch, payload)
        ledger = json.loads(queue.observation_outages_path.read_text())
        ledger["outages"].append(fault)
        queue.observation_outages_path.write_text(json.dumps(ledger), encoding="utf-8")
        registry = json.loads(runner.scenario_metadata_path.read_text())
        registry["scenarios"]["F01-R"] = {**registry["scenarios"]["F01-R"], **entry}
        runner.scenario_metadata_path.write_text(json.dumps(registry), encoding="utf-8")
        _, reset = await _g2meta_phases(queue, runner, scheduler, clock, t1=t1, t2=t2)
        window = reset["seasonal_window"]
        # 10:20 to 12:00 plus the one-hour tail: 10, 11, 12 on Thursday.
        assert window["fault_cells"] == [
            {"cell": thu + h, "kst": label, "faults": ["bank-stall"]}
            for h, label in ((10, "목 19시"), (11, "목 20시"), (12, "목 21시"))
        ], case
        assert [f["id"] for f in window["faults_counted"]] == ["bank-stall"]
        assert window["origins"]["manual"]["keys"] == ["outage_cells", "outages_counted", "fault_cells",
                                                       "faults_counted", "outage_overlap_cells",
                                                       "fault_overlap_cells", "scenario_faults"]
        assert window["origins"]["runner"]["keys"] == ["injection_cells", "runs_counted", "injection_overlap_cells"]
        assert window["origins"]["manual"]["from"] == str(queue.observation_outages_path)
        if expected is None:
            assert window["scenario_faults"] == [] and window["fault_overlap_cells"] == [], case
            assert window["overlap"] is False, case
        else:
            assert window["scenario_faults"] == [{"id": "bank-stall", "start": "2026-07-09T10:20:00Z",
                                                  "end": "2026-07-09T12:00:00Z", "target": "bank db",
                                                  "matched_by": expected}], case
            assert window["fault_overlap_cells"] == [{"cell": thu + 11, "kst": "목 20시"}], case
            assert window["overlap"] is True and window["overlap_cells"] == [{"cell": thu + 11, "kst": "목 20시"}]


@pytest.mark.asyncio
async def test_expired_golden_stream_and_a_clean_injection_cell(tmp_path: Path, monkeypatch) -> None:
    queue, runner, scheduler, clock = _g2meta_queue(tmp_path, monkeypatch, {
        "restored_at": "2026-07-16T08:01:00Z",
        "golden_stream_generation": 1985,
        # Seven days after the capture: the observer refuses the golden generation.
        "golden_stream_boot_load_until": "2026-07-16T08:00:59Z",
    })
    _, reset = await _g2meta_phases(queue, runner, scheduler, clock,
                                    t1="2026-07-16T11:10:00Z", t2="2026-07-16T11:15:00Z")
    assert reset["golden_stream_valid"] is False
    assert reset["seasonal_window"]["overlap"] is False
    assert reset["seasonal_window"]["overlap_cells"] == []


@pytest.mark.asyncio
async def test_golden_stream_valid_boundary_and_a_generation_that_never_expires(
    tmp_path: Path, monkeypatch
) -> None:
    """observer refuses valid_until_ms <= now: a restore exactly at the deadline is
    invalid. A generation read without any positive valid_until never expires."""
    queue, runner, scheduler, clock = _g2meta_queue(tmp_path, monkeypatch, {
        "restored_at": "2026-07-16T08:01:00Z",
        "golden_stream_generation": 1985,
        "golden_stream_boot_load_until": "2026-07-16T08:01:00Z",
    })
    _, reset = await _g2meta_phases(queue, runner, scheduler, clock,
                                    t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    assert reset["golden_stream_valid"] is False
    queue, runner, scheduler, clock = _g2meta_queue(tmp_path / "never", monkeypatch, {
        "restored_at": "2026-07-16T08:01:00Z",
        "golden_stream_generation": 1985,
        "golden_stream_boot_load_until": None,
    })
    _, reset = await _g2meta_phases(queue, runner, scheduler, clock,
                                    t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    assert reset["golden_stream_boot_load_until"] is None and reset["golden_stream_valid"] is True


@pytest.mark.asyncio
async def test_periodic_profiles_or_a_legacy_policy_make_the_window_relevant(
    tmp_path: Path, monkeypatch
) -> None:
    queue, runner, scheduler, clock = _g2meta_queue(tmp_path, monkeypatch, {
        "golden_stream_generation": 1985, "golden_stream_periodic_count": 12,
        "observer_band_sources": NO_BAND_OVERRIDE,
    })
    _, reset = await _g2meta_phases(queue, runner, scheduler, clock,
                                    t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    assert reset["seasonal_window"]["judgement"] == {"relevant": True, "reason": "주기 프로필 12"}
    queue, runner, scheduler, clock = _g2meta_queue(tmp_path / "legacy", monkeypatch, {
        "golden_stream_generation": 1985, "golden_stream_periodic_count": 0,
        "observer_band_sources": {**NO_BAND_OVERRIDE, "detection_policy": "legacy_envelope"},
    })
    _, reset = await _g2meta_phases(queue, runner, scheduler, clock,
                                    t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    assert reset["observer_band_strategy"]["value"] == "legacy_envelope"
    assert reset["observer_band_strategy"]["source"] == "detection_policy"
    assert reset["seasonal_window"]["judgement"] == {"relevant": True, "reason": "밴드 legacy_envelope"}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"golden_stream_periodic_count": 0, "observer_band_sources": NO_BAND_OVERRIDE},
         {"periodic_count": 0, "band_sources": NO_BAND_OVERRIDE}),
        ({}, {"periodic_count": None, "band_sources": None}),
        ({"golden_stream_periodic_count": True, "observer_band_sources": []},
         {"periodic_count": None, "band_sources": None}),
        ({"golden_stream_periodic_count": -1, "observer_band_sources": "x"},
         {"periodic_count": None, "band_sources": None}),
    ],
)
def test_parse_golden_observer_reads_the_restore_result(payload, expected) -> None:
    result = subprocess.CompletedProcess(["ssh"], 0, json.dumps(payload), "")
    assert LiveScenarioQueue._parse_golden_observer(result) == expected
    assert LiveScenarioQueue._parse_golden_observer(subprocess.CompletedProcess(["ssh"], 0, "[]", "")) == {
        "periodic_count": None, "band_sources": None}


@pytest.mark.asyncio
async def test_restore_without_stream_fields_falls_back_to_the_queue_clock(
    tmp_path: Path, monkeypatch
) -> None:
    queue, runner, scheduler, clock = _g2meta_queue(tmp_path, monkeypatch, {})
    queue.observation_outages_path = tmp_path / "absent.json"
    state, reset = await _g2meta_phases(queue, runner, scheduler, clock,
                                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    assert state.cycle_golden_stream == {
        "generation": None, "boot_load_until": None, "restored_at": "2026-07-16T08:00:00Z", "valid": None,
        "periodic_count": None,
        "band_strategy": {"value": None, "source": "unknown", "coverage_overrides": None, "sources": None},
    }
    assert reset["golden_stream_valid"] is None
    window = reset["seasonal_window"]
    assert window["end"] == "2026-07-16T08:00:00Z"
    assert window["sources"]["outages_status"] == "missing"
    assert window["outage_cells"] == []
    assert any("관측 정지 기록을 읽지 못했다" in line for line in window["limits"])


@pytest.mark.asyncio
async def test_a_failing_window_computation_never_blocks_the_cycle(tmp_path: Path, monkeypatch) -> None:
    from app import seasonal_window

    def boom(*_args, **_kwargs):
        raise OSError("runs root unreadable")

    monkeypatch.setattr(seasonal_window, "compute", boom)
    queue, runner, scheduler, clock = _g2meta_queue(tmp_path, monkeypatch, {
        "restored_at": "2026-07-16T08:01:00Z",
        "golden_stream_generation": 1985,
        "golden_stream_boot_load_until": "2026-07-20T16:24:00Z",
    })
    _, reset = await _g2meta_phases(queue, runner, scheduler, clock,
                                    t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    assert reset["seasonal_window"] == {
        "status": "error", "error": "OSError: runs root unreadable",
        "judgement": {"relevant": None, "reason": "모름(밴드 전략, 주기 프로필 수, 시리즈별 덮어쓰기 수)"},
    }
    assert reset["golden_stream_valid"] is True


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"golden_stream_generation": 1985, "golden_stream_boot_load_until": "2026-11-19T16:24:00Z",
          "restored_at": "2026-11-12T19:00:00Z"},
         {"generation": 1985, "boot_load_until": "2026-11-19T16:24:00Z", "restored_at": "2026-11-12T19:00:00Z"}),
        # KST offsets are normalized to UTC.
        ({"golden_stream_generation": 0, "golden_stream_boot_load_until": "2026-11-20T01:24:00+09:00"},
         {"generation": 0, "boot_load_until": "2026-11-19T16:24:00Z", "restored_at": None}),
        ({}, {"generation": None, "boot_load_until": None, "restored_at": None}),
        ({"golden_stream_generation": True, "golden_stream_boot_load_until": "2026-11-19 16:24"},
         {"generation": None, "boot_load_until": None, "restored_at": None}),
        ({"golden_stream_generation": -1, "golden_stream_boot_load_until": "2026-11-19T16:24:00"},
         {"generation": None, "boot_load_until": None, "restored_at": None}),
        ({"golden_stream_generation": "1985", "restored_at": 5},
         {"generation": None, "boot_load_until": None, "restored_at": None}),
    ],
)
def test_parse_golden_stream_reads_the_restore_result(payload, expected) -> None:
    result = subprocess.CompletedProcess(["ssh"], 0, json.dumps(payload), "")
    assert LiveScenarioQueue._parse_golden_stream(result) == expected


def test_parse_golden_stream_tolerates_non_object_stdout() -> None:
    empty = {"generation": None, "boot_load_until": None, "restored_at": None}
    assert LiveScenarioQueue._parse_golden_stream(subprocess.CompletedProcess(["ssh"], 0, "[]", "")) == empty
    assert LiveScenarioQueue._parse_golden_stream(subprocess.CompletedProcess(["ssh"], 0, "not json", "")) == empty
    assert LiveScenarioQueue._parse_golden_stream(None) == empty


@pytest.mark.asyncio
async def test_resume_from_pause_reenters_cycle_reset(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    paused = queue._pause(state, "operator halt")
    assert paused.phase == "paused"

    resumed = await queue.resume()
    assert resumed.phase == "cycle_reset"
    assert resumed.current_scenario_id is None
    assert resumed.cycle_started_at is None


@pytest.mark.asyncio
async def test_cycle_restart_excuses_failed_run_from_clean_window(tmp_path: Path) -> None:
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id

    # Injection produced a failed (non-dirty) run -> cycle restarts.
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": False})
    state = await queue.tick()
    assert state.phase == "cycle_reset"
    assert state.cycle_restart_counts == {"F01-R": 1}

    marker = runner.artifact_store.root / run_id / "clean-window-excused.json"
    assert marker.is_file()
    doc = json.loads(marker.read_text())
    assert doc["reason"] == "cycle-restart"
    assert doc["scenario_id"] == "F01-R"
    assert doc["excused_at"].endswith("Z")


@pytest.mark.asyncio
async def test_cycle_capture_complete_excuses_run_from_clean_window(tmp_path: Path) -> None:
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()  # -> cooldown
    clock.value = state_expected(state)
    await queue.tick()  # -> waiting_capture

    scheduler.jobs[run_id].status = "completed"
    (runner.artifact_store.root / run_id / "capture-complete.json").write_text(
        "{}\n", encoding="utf-8"
    )
    state = await queue.tick()  # capture done -> next cycle_reset
    assert state.phase == "cycle_reset"

    marker = runner.artifact_store.root / run_id / "clean-window-excused.json"
    assert marker.is_file()
    assert json.loads(marker.read_text())["reason"] == "cycle-complete"


@pytest.mark.asyncio
async def test_v2_path_never_writes_cycle_clean_window_excuse(tmp_path: Path) -> None:
    # The v2 queue (CYCLE_MODE off) must not gain the cycle exemption marker on
    # its normal capture-complete path.
    from tests.test_live_queue import make_queue

    queue, runner, _, scheduler, clock = make_queue(tmp_path)
    await queue.start()
    state = await queue.tick()
    run_id = state.current_run_id
    runner.current = runner.current.model_copy(
        update={"status": "succeeded", "finished_at": clock.now(), "exit_code": 0}
    )
    scheduler.jobs[run_id] = SimpleNamespace(
        status="pending", t2="2026-07-16T08:10:00Z", failure=None
    )
    await queue.tick()  # -> waiting_capture
    scheduler.jobs[run_id].status = "completed"
    capture = runner.artifact_store.root / run_id / "capture-complete.json"
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("{}\n", encoding="utf-8")
    runner.current = None
    state = await queue.tick()  # -> waiting_clean_window (v2)

    assert state.phase == "waiting_clean_window"
    assert not (runner.artifact_store.root / run_id / "clean-window-excused.json").is_file()


class FakeTopologyCollector:
    def __init__(self, bundle_dir: Path) -> None:
        self.bundle_dir = Path(bundle_dir)
        self.started = False
        self.stopped = False
        self.run_id = None
        self.window_end = None

    def start(self) -> None:
        self.started = True

    def set_window_end(self, window_end) -> None:
        self.window_end = window_end

    def stop(self) -> None:
        self.stopped = True

    def set_run_id(self, run_id: str) -> None:
        self.run_id = run_id


@pytest.mark.asyncio
async def test_cycle_injection_writes_topology_bundle_marker(tmp_path: Path) -> None:
    created: list[FakeTopologyCollector] = []

    def factory(bundle_dir):
        collector = FakeTopologyCollector(bundle_dir)
        created.append(collector)
        return collector

    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    queue.topology_collector_factory = factory

    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id

    # Collector started at cycle_reset, bound + marker written at injection.
    assert created and created[0].started is True
    assert "cycle-topology" in str(created[0].bundle_dir)
    assert created[0].run_id == run_id
    marker = runner.artifact_store.root / run_id / "topology-bundle.path"
    assert marker.is_file()
    assert marker.read_text().strip() == str(created[0].bundle_dir)

    # Collector is stopped when the cycle's capture completes.
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()  # -> cooldown
    # v4 TOPO: at cooldown entry the collector is bound to the capture window end
    # phases.json names, so no snapshot query runs during the capture exports.
    phases = json.loads((runner.artifact_store.root / run_id / "phases.json").read_text())
    assert phases["capture_end"] == "2026-07-16T10:45:00Z"
    assert created[0].window_end == datetime(2026, 7, 16, 10, 45, tzinfo=timezone.utc)
    assert created[0].stopped is False
    clock.value = state_expected(state)
    await queue.tick()  # -> waiting_capture
    assert created[0].window_end == datetime(2026, 7, 16, 10, 45, tzinfo=timezone.utc)
    scheduler.jobs[run_id].status = "completed"
    (runner.artifact_store.root / run_id / "capture-complete.json").write_text(
        "{}\n", encoding="utf-8"
    )
    await queue.tick()  # capture done
    assert created[0].stopped is True


@pytest.mark.parametrize("hook", ["raises", "missing"])
@pytest.mark.asyncio
async def test_topology_window_end_binding_is_fail_open(tmp_path: Path, hook: str) -> None:
    """v4 TOPO: a collector whose window-end hook fails, or that has none, must not
    stop the cycle: cooldown is entered, phases.json is written, the collector
    keeps running until the capture completes as before."""

    class Raising(FakeTopologyCollector):
        def set_window_end(self, window_end) -> None:
            raise RuntimeError("hook broke")

    class Missing:  # a collector from before the hook existed
        def __init__(self, bundle_dir: Path) -> None:
            self.bundle_dir = Path(bundle_dir)
            self.started = self.stopped = False
            self.run_id = self.window_end = None

        def start(self) -> None:
            self.started = True

        def stop(self) -> None:
            self.stopped = True

        def set_run_id(self, run_id: str) -> None:
            self.run_id = run_id

    created: list = []

    def factory(bundle_dir):
        collector = (Raising if hook == "raises" else Missing)(bundle_dir)
        created.append(collector)
        return collector

    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    queue.topology_collector_factory = factory
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()  # -> cooldown despite the hook
    assert state.phase == "cycle_cooldown"
    phases = json.loads((runner.artifact_store.root / run_id / "phases.json").read_text())
    assert phases["capture_end"] == "2026-07-16T10:45:00Z"
    assert created[0].window_end is None and created[0].stopped is False
    assert queue._topology_collector is created[0]
    clock.value = state_expected(state)
    state = await queue.tick()  # -> waiting_capture
    assert state.phase == "waiting_capture"
    scheduler.jobs[run_id].status = "completed"
    (runner.artifact_store.root / run_id / "capture-complete.json").write_text(
        "{}\n", encoding="utf-8"
    )
    await queue.tick()  # capture done
    assert created[0].stopped is True


@pytest.mark.asyncio
async def test_v2_path_never_writes_topology_bundle_marker(tmp_path: Path) -> None:
    from tests.test_live_queue import make_queue

    queue, runner, _, scheduler, clock = make_queue(tmp_path)
    # Even if a factory were present, the v2 path must never touch it.
    queue.topology_collector_factory = lambda bundle_dir: FakeTopologyCollector(bundle_dir)
    await queue.start()
    state = await queue.tick()
    run_id = state.current_run_id

    assert not (runner.artifact_store.root / run_id / "topology-bundle.path").is_file()
    assert queue._topology_collector is None


@pytest.mark.asyncio
async def test_cycle_injection_opts_out_of_isolation_checks(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    # The cycle path tells the runner to skip clean-window / scenario_overlap so a
    # prior cycle run left inside the 30m overlap window cannot block injection.
    assert runner.skip_isolation_checks_seen is True


@pytest.mark.asyncio
async def test_resume_resets_cycle_restart_counts(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    # Simulate a scenario that already burned its restart budget.
    queue._write(state.model_copy(update={"cycle_restart_counts": {"F01-R": 2}}))
    paused = queue._pause(queue.snapshot(), "operator halt")
    assert paused.phase == "paused"

    resumed = await queue.resume()
    assert resumed.phase == "cycle_reset"
    assert resumed.cycle_restart_counts == {}


@pytest.mark.asyncio
async def test_cancel_closes_paused_queue_so_next_start_works(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    queue._pause(state, "DIRTY coordinator state blocks the live queue")

    with pytest.raises(RuntimeError, match="paused"):
        await queue.start()

    cancelled = await queue.cancel(reason="scenario on hold")
    assert cancelled.phase == "completed"
    assert cancelled.current_scenario_id is None
    assert cancelled.current_run_id is None
    assert "scenario on hold" in cancelled.reason
    assert "DIRTY coordinator state" in cancelled.reason

    restarted = await queue.start()
    assert restarted.phase == "cycle_reset"
    assert restarted.queue_id != cancelled.queue_id


@pytest.mark.asyncio
async def test_cancel_refuses_unpaused_queue(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    await queue.start()
    await queue.tick()  # -> cycle_normal
    with pytest.raises(RuntimeError, match="only a paused"):
        await queue.cancel()
    assert queue.snapshot().phase == "cycle_normal"


@pytest.mark.asyncio
async def test_collector_restart_wipes_stale_bundle_dir(tmp_path: Path) -> None:
    gen = {"n": 0}

    def factory(bundle_dir):
        directory = Path(bundle_dir)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"gen{gen['n']}.json").write_text("x", encoding="utf-8")
        gen["n"] += 1
        return FakeTopologyCollector(bundle_dir)

    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    queue.topology_collector_factory = factory
    await queue.start()
    await queue.tick()  # cycle_reset -> normal, starts collector (writes gen0)

    bundle = queue._cycle_topology_dir(queue.snapshot())
    assert (bundle / "gen0.json").is_file()
    # An orphan left by the previous collector instance (manifest can't cover it).
    (bundle / "orphan.json").write_text("stale", encoding="utf-8")

    # A restart reuses the same bundle dir; the wipe must clear stale files so the
    # fresh manifest exactly describes the directory (capture ingest contract).
    queue._start_cycle_topology(queue.snapshot())
    assert not (bundle / "gen0.json").exists()
    assert not (bundle / "orphan.json").exists()
    assert (bundle / "gen1.json").is_file()


@pytest.mark.asyncio
async def test_start_route_passes_the_optional_subset_body(monkeypatch) -> None:
    """The web button posts no body; the operation harness posts {"scenario_ids": [...]}."""
    from httpx import ASGITransport, AsyncClient

    from app import main

    calls = []

    class FakeQueue:
        async def start(self, scenario_ids=None):
            calls.append(scenario_ids)
            raise RuntimeError("stop here")

    monkeypatch.setattr(main, "get_live_queue", lambda: FakeQueue())
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as client:
        no_body = await client.post("/api/live-queue/start")
        subset = await client.post("/api/live-queue/start", json={"scenario_ids": ["F30-R"]})

    assert (no_body.status_code, subset.status_code) == (409, 409)
    assert calls == [None, ["F30-R"]]


# ---------------------------------------------------------------------------
# U7: decoy and routine deployments inside the cycle
# ---------------------------------------------------------------------------
from app.decoys import build_schedule, cycle_seed, load_decoy_policy  # noqa: E402
from tests.test_decoys import policy_document  # noqa: E402

CLEAN_SIGNALS = {
    "baseline_loadgen_alive": 1.0,
    "achieved_rps": 4.0,
    "diurnal_rps_floor": 1.0,
    "user_5xx_rate": 0.0,
    "entry_p95_sec": 0.05,
    "prev_pool_pending": 0.0,
}


class DecoyAwareProbe:
    """Preflight probe double: the alerts and open incidents it sees, and the
    same alarm-filter hook the production probe exposes."""

    def __init__(self, alerts=(), open_incidents=0) -> None:
        self.alerts = list(alerts)
        self.open_incidents = open_incidents
        self.alarm_filter = None
        self.last_excused_alarms: list[dict] = []
        self.filters_seen: list[bool] = []

    def set_alarm_filter(self, alarm_filter) -> None:
        self.alarm_filter = alarm_filter

    def collect(self, *, now):
        self.filters_seen.append(self.alarm_filter is not None)
        remaining, self.last_excused_alarms = (
            self.alarm_filter(self.alerts) if self.alarm_filter else (self.alerts, [])
        )
        return {
            **CLEAN_SIGNALS,
            "active_alarms": float(len(remaining)),
            "open_incidents": float(self.open_incidents),
        }


class FakeDecoyExecutor:
    def __init__(self, *, polls_until_done=1, never_done=()) -> None:
        self.applied: list[str] = []
        self.undone: list[str] = []
        self.polls: dict[str, int] = {}
        self.polls_until_done = polls_until_done
        self.never_done = set(never_done)

    def apply(self, record) -> None:
        self.applied.append(record.id)

    def rollout_done(self, record) -> bool:
        self.polls[record.id] = self.polls.get(record.id, 0) + 1
        return record.id not in self.never_done and self.polls[record.id] >= self.polls_until_done

    def undo(self, record) -> None:
        self.undone.append(record.id)


def _decoy_queue(
    tmp_path: Path, monkeypatch=None, *, seed=None, probe=None, executor=None, **policy_overrides
):
    policy_path = tmp_path / "decoy-deployments.json"
    policy_path.write_text(json.dumps(policy_document(**policy_overrides)), encoding="utf-8")
    if seed is not None:
        monkeypatch.setattr("app.live_queue.cycle_seed", lambda *args: seed)
    executor = executor or FakeDecoyExecutor()
    queue, runner, coordinator, scheduler, clock = make_cycle_queue(
        tmp_path,
        decoy_policy_path=policy_path,
        decoy_executor=executor,
        preflight_probe=probe,
    )
    return queue, runner, scheduler, clock, executor, policy_path


def _seed_with(predicate) -> int:
    policy, _ = load_decoy_policy_from_document()
    for seed in range(5000):
        records = build_schedule(
            policy, seed=seed, scenario_id="F01-R", scenario={"domain": "commerce"},
            cycle_start=NOW, buffer_start=NOW + timedelta(hours=2),
        )
        if predicate(records):
            return seed
    raise AssertionError("no seed satisfies the predicate")


def load_decoy_policy_from_document():
    from app.decoys import DecoyPolicy

    return DecoyPolicy.model_validate(policy_document()), None


def _parse(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


async def _walk_normal(queue, clock, *, step=timedelta(seconds=30)):
    """Tick through the 2h normal phase the way the worker loop would."""
    state = queue.snapshot()
    end = _parse(state.expected_transition_at)
    while clock.value < end:
        clock.value = min(clock.value + step, end)
        state = await queue.tick()
        if state.phase != "cycle_normal":
            break
    return state


@pytest.mark.asyncio
async def test_cycle_plans_decoys_from_the_recorded_seed(tmp_path: Path) -> None:
    """Completion condition 1: the schedule is the seeded one, reproducible from
    values the recording keeps (queue id, scenario, cycle start)."""
    queue, _, _, _, _, policy_path = _decoy_queue(tmp_path)
    await queue.start()
    state = await queue.tick()  # -> cycle_normal

    seed = cycle_seed("testbed-v4-decoy", state.queue_id, "F01-R", state.cycle_started_at)
    policy, digest = load_decoy_policy(policy_path)
    registry = json.loads(queue.runner.scenario_metadata_path.read_text())["scenarios"]["F01-R"]
    expected = build_schedule(
        policy, seed=seed, scenario_id="F01-R", scenario=registry,
        cycle_start=NOW, buffer_start=NOW + timedelta(hours=2),
    )
    assert state.cycle_decoy_seed == seed
    assert state.cycle_decoy_policy_sha256 == digest
    assert state.cycle_decoys == expected


@pytest.mark.asyncio
async def test_cycle_runs_decoys_on_time_and_records_them_for_the_capture(
    tmp_path: Path, monkeypatch
) -> None:
    seed = _seed_with(
        lambda records: len(records) >= 2
        and any(r.kind in {"restart", "config_rollout"} for r in records)
        and {r.window for r in records} == {"normal", "near_fault"}
    )
    probe = DecoyAwareProbe()
    queue, runner, _, clock, executor, _ = _decoy_queue(
        tmp_path, monkeypatch, seed=seed, probe=probe
    )
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    planned = list(state.cycle_decoys)

    state = await _walk_normal(queue, clock)
    assert state.phase == "cycle_buffer"
    assert executor.applied == [record.id for record in planned]
    for before, after in zip(planned, state.cycle_decoys):
        assert after.status == "applied"
        started = _parse(after.started_at)
        assert _parse(before.planned_at) <= started <= _parse(before.planned_at) + timedelta(seconds=30)
        assert _parse(after.finished_at) < _parse(state.cycle_buffer_started_at)

    clock.value = state_expected(state)
    state = await queue.tick()  # buffer end -> running
    assert state.phase == "running"
    document = json.loads(
        (runner.artifact_store.root / state.current_run_id / "decoys.json").read_text()
    )
    assert document["seed"] == seed
    assert document["scenario_id"] == "F01-R"
    assert document["cycle_start"] == "2026-07-16T08:00:00Z"
    assert [item["id"] for item in document["decoys"]] == [r.id for r in planned]
    assert all(item["status"] == "applied" for item in document["decoys"])
    preflight = json.loads(
        (runner.artifact_store.root / state.current_run_id / "preflight.json").read_text()
    )
    assert preflight["verdict"] == "clean"
    assert preflight["excused_alarms"] == []
    assert probe.filters_seen == [True]


@pytest.mark.asyncio
async def test_missed_decoys_are_skipped_and_a_stuck_rollout_is_undone(
    tmp_path: Path, monkeypatch
) -> None:
    seed = _seed_with(
        lambda records: len(records) >= 2
        and records[0].kind in {"restart", "config_rollout"}
    )
    queue, _, _, clock, executor, _ = _decoy_queue(
        tmp_path, monkeypatch, seed=seed,
        executor=FakeDecoyExecutor(never_done={"d1"}),
    )
    await queue.start()
    state = await queue.tick()
    first = state.cycle_decoys[0]

    clock.value = _parse(first.planned_at)
    state = await queue.tick()
    assert state.cycle_decoys[0].status == "rolling"
    clock.value += timedelta(seconds=420)  # rollout timeout
    state = await queue.tick()
    assert state.cycle_decoys[0].status == "rolled_back"
    assert executor.undone == ["d1"]

    # The runner was away until the normal phase ended: nothing runs late into
    # the buffer, and the misses are recorded rather than dropped.
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer"
    assert all(record.status == "skipped" for record in state.cycle_decoys[1:])
    assert executor.applied == ["d1"]


@pytest.mark.asyncio
async def test_a_policy_domain_without_domain_words_pauses_with_the_reason(tmp_path: Path) -> None:
    """U7b review M2: a decoy policy with a domain the runner has no domain
    words for is refused, not read as "never named". The queue pauses before
    any decoy is planned and says why."""
    queue, _, _, _, executor, _ = _decoy_queue(
        tmp_path,
        domain_namespaces={"commerce": "rca-testbed-commerce", "logistics": "rca-testbed-logistics"},
    )
    await queue.start()
    state = await queue.tick()
    assert state.phase == "paused"
    assert "decoy plan failed for F01-R" in state.reason
    assert "logistics" in state.reason and "no domain words" in state.reason
    assert state.cycle_decoys == [] and executor.applied == []


@pytest.mark.asyncio
async def test_decoys_off_keeps_the_former_records(tmp_path: Path) -> None:
    """Without a policy the runner writes no decoys.json and the preflight
    record keeps exactly its former keys (meta.json additions only)."""
    probe = DecoyAwareProbe()
    queue, runner, _, _, clock = make_cycle_queue(tmp_path, preflight_probe=probe)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")

    run_dir = runner.artifact_store.root / state.current_run_id
    assert state.cycle_decoys == [] and state.cycle_decoy_seed is None
    assert not (run_dir / "decoys.json").exists()
    preflight = json.loads((run_dir / "preflight.json").read_text())
    assert set(preflight) == {"window", "verdict", "checked_at", "waited_sec", "checks", "ai_judgement"}
    assert probe.filters_seen == [False]


def _decoy_alarm(record, *, service=None):
    return {
        "state": "firing",
        "labels": {"alertname": "latency", "service_name": service or record.service_name},
        "activeAt": record.started_at,
    }


# The excuse holds only while the preflight runs within the grace of the decoy's
# finish. A near-fault decoy finishes at least ~22 minutes before the preflight,
# so the excuse path is exercised with a policy grace of 40 minutes; the shipped
# 15 minutes is checked by the test that a lingering decoy alarm blocks.
WIDE_GRACE = 2400


async def _to_buffer_end_with_applied_decoy(tmp_path, monkeypatch, probe, *, grace=WIDE_GRACE):
    seed = _seed_with(
        lambda records: any(
            r.kind in {"restart", "config_rollout"} and r.window == "near_fault" for r in records
        )
    )
    queue, runner, scheduler, clock, executor, _ = _decoy_queue(
        tmp_path, monkeypatch, seed=seed, probe=probe, alarm_excuse_grace_sec=grace
    )
    await queue.start()
    await queue.tick()
    state = await _walk_normal(queue, clock)
    assert state.phase == "cycle_buffer"
    decoy = [
        r for r in state.cycle_decoys if r.kind in {"restart", "config_rollout"} and r.window == "near_fault"
    ][-1]
    clock.value = state_expected(state)
    return queue, runner, state, decoy, clock


@pytest.mark.asyncio
async def test_preflight_excuses_the_alarm_a_decoy_rollout_explains(tmp_path: Path, monkeypatch) -> None:
    probe = DecoyAwareProbe()
    queue, runner, _, decoy, _ = await _to_buffer_end_with_applied_decoy(tmp_path, monkeypatch, probe)
    probe.alerts = [_decoy_alarm(decoy)]

    state = await queue.tick()

    assert state.phase == "running"
    preflight = json.loads(
        (runner.artifact_store.root / state.current_run_id / "preflight.json").read_text()
    )
    assert preflight["verdict"] == "clean"
    assert {c["name"]: c["value"] for c in preflight["checks"]}["active_alarms"] == 0.0
    assert [item["decoy_id"] for item in preflight["excused_alarms"]] == [decoy.id]


@pytest.mark.asyncio
async def test_preflight_still_refuses_an_alarm_no_decoy_explains(tmp_path: Path, monkeypatch) -> None:
    probe = DecoyAwareProbe()
    queue, runner, _, decoy, _ = await _to_buffer_end_with_applied_decoy(tmp_path, monkeypatch, probe)
    probe.alerts = [_decoy_alarm(decoy), _decoy_alarm(decoy, service="commerce-somewhere-else")]

    state = await queue.tick()

    assert state.phase == "cycle_reset"
    assert "preflight not clean" in state.reason
    # The reason names the check that shut the gate, with its value (11-13: it
    # said only "(dirty)" and the operator could not tell why).
    assert "active_alarms=1 (fail, eq 0)" in state.reason
    assert runner.started == []


@pytest.mark.asyncio
async def test_sweep_closes_lingering_incidents_when_only_decoy_alarms_fire(
    tmp_path: Path, monkeypatch
) -> None:
    """Before U7 a decoy's alarm counted as a second hard failure, so the sweep
    refused and the cycle restarted: the decoy was read as residue."""
    probe = DecoyAwareProbe(open_incidents=1)
    closed = []

    def close_open_incidents():
        closed.append(True)
        probe.open_incidents = 0
        return [{"id": "inc-1", "status": "open", "title": "t"}]

    monkeypatch.setattr("app.incident_close.close_open_incidents", close_open_incidents)
    queue, runner, _, decoy, _ = await _to_buffer_end_with_applied_decoy(tmp_path, monkeypatch, probe)
    probe.alerts = [_decoy_alarm(decoy)]

    state = await queue.tick()

    assert closed == [True]
    assert state.phase == "running"


@pytest.mark.asyncio
async def test_sweep_does_not_close_incidents_beside_a_real_alarm(tmp_path: Path, monkeypatch) -> None:
    probe = DecoyAwareProbe(open_incidents=1)
    closed = []
    monkeypatch.setattr(
        "app.incident_close.close_open_incidents", lambda: closed.append(True) or []
    )
    queue, runner, _, decoy, _ = await _to_buffer_end_with_applied_decoy(tmp_path, monkeypatch, probe)
    probe.alerts = [_decoy_alarm(decoy, service="commerce-somewhere-else")]

    state = await queue.tick()

    assert closed == []
    assert state.phase == "cycle_reset"


@pytest.mark.asyncio
async def test_a_refused_sweep_restarts_with_the_refusal_in_the_reason(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """11-13 G2: open incidents were the only failure, every close was refused
    with 403 forbidden origin, and the restart reason said only "(dirty)"."""
    from app.incident_close import IncidentCloseError

    probe = DecoyAwareProbe(open_incidents=102)

    def refuse():
        raise IncidentCloseError(
            closed=[],
            failed=[{"id": "inc-1", "status": "active", "title": "t",
                     "error": 'HTTP 403 {"message":"forbidden origin"}'}],
        )

    monkeypatch.setattr("app.incident_close.close_open_incidents", refuse)
    queue, runner, _, decoy, _ = await _to_buffer_end_with_applied_decoy(tmp_path, monkeypatch, probe)
    probe.alerts = [_decoy_alarm(decoy)]

    with caplog.at_level("WARNING", logger="scenario_runner.live_queue"):
        state = await queue.tick()

    assert state.phase == "cycle_reset"
    assert runner.started == []
    assert "preflight not clean at buffer end (dirty): open_incidents=102 (fail, eq 0)" in state.reason
    assert "incident sweep failed: IncidentCloseError" in state.reason
    assert "forbidden origin" in state.reason
    persisted = json.loads(queue.state_path.read_text())
    assert persisted["reason"] == state.reason
    assert "lingering incident sweep failed" in caplog.text


@pytest.mark.asyncio
async def test_a_decoy_alarm_still_firing_after_the_grace_blocks(tmp_path: Path, monkeypatch) -> None:
    """U7-review B2: with the shipped 15-minute grace, an alarm on the decoy's
    target that is still firing at the preflight (over 20 minutes after any
    near-fault decoy finished) is residue, not an excuse."""
    probe = DecoyAwareProbe()
    queue, runner, _, decoy, _ = await _to_buffer_end_with_applied_decoy(
        tmp_path, monkeypatch, probe, grace=900
    )
    probe.alerts = [_decoy_alarm(decoy)]

    state = await queue.tick()

    assert state.phase == "cycle_reset"
    assert runner.started == []


@pytest.mark.asyncio
async def test_a_rollback_still_rolling_at_buffer_end_restarts_the_cycle(
    tmp_path: Path, monkeypatch
) -> None:
    """U7-review: a decoy undone at the buffer starts a rollback nobody waited
    for. If it is still rolling when the buffer ends, the window is not clean."""
    seed = _seed_with(
        lambda records: bool(records) and records[-1].kind in {"restart", "config_rollout"}
    )
    executor = FakeDecoyExecutor(never_done={f"d{n}" for n in range(1, 10)})
    queue, runner, _, clock, _, _ = _decoy_queue(
        tmp_path, monkeypatch, seed=seed, probe=DecoyAwareProbe(), executor=executor
    )
    await queue.start()
    state = await queue.tick()
    last = state.cycle_decoys[-1]
    clock.value = _parse(last.planned_at)
    await queue.tick()  # last decoy starts rolling and never becomes healthy
    clock.value = state_expected(queue.snapshot())
    state = await queue.tick()  # -> buffer: one last check, then undo
    assert state.phase == "cycle_buffer"
    assert state.cycle_decoys[-1].status == "rolled_back"

    clock.value = state_expected(state)
    state = await queue.tick()

    assert state.phase == "cycle_reset"
    assert "rollback still rolling" in state.reason
    assert runner.started == []


@pytest.mark.asyncio
async def test_decoys_on_with_zero_drawn_still_records_an_empty_excuse_list(
    tmp_path: Path, monkeypatch
) -> None:
    seed = _seed_with(lambda records: records == [])
    probe = DecoyAwareProbe()
    queue, runner, _, clock, _, _ = _decoy_queue(tmp_path, monkeypatch, seed=seed, probe=probe)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")

    run_dir = runner.artifact_store.root / state.current_run_id
    assert json.loads((run_dir / "decoys.json").read_text())["decoys"] == []
    assert json.loads((run_dir / "preflight.json").read_text())["excused_alarms"] == []

# --- U1: cycle ticks keep the event loop free -------------------------------


class SlowRestoreRunner(FakeRestoreRunner):
    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay

    def __call__(self, cmd, **kwargs):
        import time

        time.sleep(self.delay)
        return super().__call__(cmd, **kwargs)


def _golden_queue(tmp_path: Path, monkeypatch, *, delay: float):
    monkeypatch.setenv("MODEL_SNAPSHOT_SSH_TARGET", "ydkim@192.168.230.119")
    queue, runner, coordinator, scheduler, clock = make_cycle_queue(tmp_path)
    ssh_key = queue.state_path.parent / "ssh_key"
    ssh_key.write_text("key", encoding="utf-8")
    queue.golden_reset_enabled = True
    queue.restore_retry_delay_sec = 0
    queue._restore_runner = SlowRestoreRunner(delay)  # type: ignore[assignment]
    queue.required_paths["ssh_key"] = ssh_key
    return queue, runner, coordinator, scheduler, clock


async def _count_beats_during(coro):
    import asyncio

    beats = 0

    async def ticker() -> None:
        nonlocal beats
        while True:
            await asyncio.sleep(0.02)
            beats += 1

    task = asyncio.create_task(ticker())
    try:
        result = await coro
    finally:
        task.cancel()
    return result, beats


@pytest.mark.asyncio
async def test_cycle_reset_golden_restore_runs_off_the_event_loop(tmp_path: Path, monkeypatch) -> None:
    """U1: cycle_reset restores the golden over ssh and thaws the trainer (up to
    900s + 60s). Inline that froze the runner's loop: the API went unanswered
    for minutes after a cycle restart (2026-10-12, 2026-10-22)."""
    import threading

    queue, runner, _, _, _ = _golden_queue(tmp_path, monkeypatch, delay=0.3)
    started_on: list[str] = []

    class Collector(FakeTopologyCollector):
        def start(self) -> None:
            started_on.append(threading.current_thread().name)
            super().start()

    queue.topology_collector_factory = lambda bundle_dir: Collector(bundle_dir)
    await queue.start()

    state, beats = await _count_beats_during(queue.tick())

    assert state.phase == "cycle_normal"
    assert beats >= 15, f"event loop was held during golden restore (beats={beats})"
    # The collector's task belongs to the loop, so its start is handed back there.
    assert started_on == [threading.main_thread().name]
    assert queue._topology_collector is not None and queue._topology_collector.started


@pytest.mark.asyncio
async def test_cycle_buffer_preflight_gate_runs_off_the_event_loop(tmp_path: Path) -> None:
    import time

    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    clock.value = state_expected(state)
    state = await queue.tick()  # -> cycle_buffer
    clock.value = state_expected(state)

    def slow_preflight(now, waited_sec, **_gate):
        time.sleep(0.4)
        return SimpleNamespace(is_clean=True, verdict="clean", checks=[])

    queue.preflight_probe = object()  # type: ignore[assignment]
    queue._evaluate_preflight = slow_preflight  # type: ignore[method-assign]
    queue._write_preflight = lambda run_id, verdict: None  # type: ignore[method-assign]

    state, beats = await _count_beats_during(queue.tick())

    assert state.phase == "running"
    assert beats >= 10, f"event loop was held during the preflight gate (beats={beats})"


@pytest.mark.asyncio
async def test_api_answers_while_a_cycle_tick_holds_a_blocking_call(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import time

    from httpx import ASGITransport, AsyncClient

    from app import main

    queue, runner, _, _, _ = _golden_queue(tmp_path, monkeypatch, delay=0.6)
    await queue.start()
    monkeypatch.setattr(main, "get_live_queue", lambda: queue)

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as client:
        began = time.monotonic()
        tick = asyncio.create_task(queue.tick())  # restore + thaw: about 1.2s
        await asyncio.sleep(0.1)
        health = await client.get("/healthz")
        live = await client.get("/api/live-queue")
        elapsed = time.monotonic() - began
        answered_mid_tick = not tick.done()
        state = await tick

    assert (health.status_code, live.status_code) == (200, 200)
    assert answered_mid_tick and elapsed < 0.5, (
        f"API waited {elapsed:.2f}s behind the cycle tick"
    )
    assert state.phase == "cycle_normal"


# --- U2: a restarted cycle waits out the previous run's effect ---------------


def _write_run_timeline(runner, run_id: str, *, applied_at: str, effect_ended_at: str | None) -> None:
    run_dir = runner.artifact_store.root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "timeline.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "level_changes": [
                    {"applied_at": applied_at, "effect_ended_at": effect_ended_at}
                ],
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_restart_after_an_injected_run_holds_the_normal_window_until_effect_end_plus_cooldown(
    tmp_path: Path,
) -> None:
    """U2: a cycle restart used to begin the next 2h normal window at once, with
    the abandoned run's recovery still echoing (F50-R dump discarded 2026-10-13).
    The window now starts no earlier than effect end + CYCLE_COOLDOWN (30m), the
    same settle a successful cycle gets after t2."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _write_run_timeline(
        runner, run_id, applied_at="2026-07-16T10:10:30Z", effect_ended_at="2026-07-16T10:20:00Z"
    )
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": False})
    clock.value = datetime(2026, 7, 16, 10, 21, tzinfo=timezone.utc)

    state = await queue.tick()
    assert state.phase == "cycle_reset"
    assert state.expected_transition_at == "2026-07-16T10:50:00Z"
    assert "held until 2026-07-16T10:50:00Z" in state.reason

    clock.value = datetime(2026, 7, 16, 10, 49, 59, tzinfo=timezone.utc)
    state = await queue.tick()
    assert state.phase == "cycle_reset"  # still settling: no golden reset, no normal window

    clock.value = datetime(2026, 7, 16, 10, 50, tzinfo=timezone.utc)
    state = await queue.tick()
    assert state.phase == "cycle_normal"
    assert state.cycle_started_at == "2026-07-16T10:50:00Z"
    assert state.expected_transition_at == "2026-07-16T12:50:00Z"


@pytest.mark.asyncio
async def test_restart_of_a_run_that_applied_nothing_resets_at_once(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_dir = runner.artifact_store.root / state.current_run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "state.json").write_text(json.dumps({"level_changes": []}), encoding="utf-8")
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": False})

    state = await queue.tick()
    assert state.phase == "cycle_reset"
    assert state.expected_transition_at == queue._format(clock.now())
    assert (await queue.tick()).phase == "cycle_normal"


@pytest.mark.asyncio
async def test_effect_still_open_at_restart_counts_from_the_restart(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    _write_run_timeline(
        runner, state.current_run_id, applied_at="2026-07-16T10:10:30Z", effect_ended_at=None
    )
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": False})
    clock.value = datetime(2026, 7, 16, 10, 30, tzinfo=timezone.utc)

    state = await queue.tick()
    assert state.expected_transition_at == "2026-07-16T11:00:00Z"


@pytest.mark.asyncio
async def test_resume_after_a_cleaned_dirty_run_waits_out_the_cooldown(tmp_path: Path) -> None:
    """U2: F63-R 2026-10-26. A watchdog left the run DIRTY, a manual cleanup
    ended its effect at 06:44:09, resume at 06:49:28 started the baseline inside
    the tail. Resume now holds cycle_reset until effect end + 30m."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _write_run_timeline(runner, run_id, applied_at="2026-07-16T10:10:30Z", effect_ended_at=None)
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": True})
    state = await queue.tick()
    assert state.phase == "paused"

    (runner.artifact_store.root / run_id / "cleanup.json").write_text(
        json.dumps({"succeeded": True, "effect_ended_at": "2026-07-16T10:20:00+00:00"}),
        encoding="utf-8",
    )
    clock.value = datetime(2026, 7, 16, 10, 25, tzinfo=timezone.utc)
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert state.expected_transition_at == "2026-07-16T10:50:00Z"
    assert "held until 2026-07-16T10:50:00Z" in state.reason

    clock.value = datetime(2026, 7, 16, 10, 40, tzinfo=timezone.utc)
    assert (await queue.tick()).phase == "cycle_reset"
    clock.value = datetime(2026, 7, 16, 10, 50, tzinfo=timezone.utc)
    state = await queue.tick()
    assert state.phase == "cycle_normal"
    assert state.cycle_started_at == "2026-07-16T10:50:00Z"


# --- U3: why a run failed reaches the API and the log ------------------------


@pytest.mark.asyncio
async def test_restart_reason_carries_the_run_failure_text_into_api_and_log(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """U3: 2026-10-22 F35-P restarted on a preflight refusal whose text never
    reached the queue: the reason named only the run, and cycle_reset cleared
    even that. The run's own reason (with the executor's stderr) now rides in
    the restart reason, stays through the normal window and is logged."""
    import logging

    from httpx import ASGITransport, AsyncClient

    from app import main

    detail = (
        "profile_apply_failed:CalledProcessError:profile control refused: profile preflight "
        "failed: tablespace of BANKING.ACCOUNTS has 267MB free, preflight needs at least 1024MB"
    )
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    queue._controller_retry_reason = lambda run_id: detail  # type: ignore[method-assign]
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": False})

    with caplog.at_level(logging.WARNING, logger="scenario_runner.live_queue"):
        state = await queue.tick()
    assert state.phase == "cycle_reset"
    assert run_id in state.reason and detail in state.reason
    assert any(detail in record.getMessage() for record in caplog.records)

    state = await queue.tick()  # nothing was applied: reset at once
    assert state.phase == "cycle_normal"
    assert detail in state.reason

    monkeypatch.setattr(main, "get_live_queue", lambda: queue)
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as client:
        body = (await client.get("/api/live-queue")).json()
    assert detail in body["reason"]


# --- review 1st round ---------------------------------------------------------


@pytest.mark.asyncio
async def test_start_after_cancel_waits_out_the_last_runs_settle(tmp_path: Path) -> None:
    """Review R2: testbed-operate holds a scenario with cancel and starts the
    next. That start built cycle_reset at now and so opened the normal window
    inside the tail of the run just cleaned up by hand (F63-R 2026-10-26)."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _write_run_timeline(runner, run_id, applied_at="2026-07-16T10:10:30Z", effect_ended_at=None)
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": True})
    assert (await queue.tick()).phase == "paused"
    (runner.artifact_store.root / run_id / "cleanup.json").write_text(
        json.dumps({"succeeded": True, "effect_ended_at": "2026-07-16T10:20:00+00:00"}),
        encoding="utf-8",
    )
    clock.value = datetime(2026, 7, 16, 10, 25, tzinfo=timezone.utc)
    await queue.cancel(reason="hold F01-R")

    state = await queue.start()

    assert state.phase == "cycle_reset"
    assert state.expected_transition_at == "2026-07-16T10:50:00Z"
    assert "held until 2026-07-16T10:50:00Z" in state.reason
    clock.value = datetime(2026, 7, 16, 10, 49, tzinfo=timezone.utc)
    assert (await queue.tick()).phase == "cycle_reset"
    clock.value = datetime(2026, 7, 16, 10, 50, tzinfo=timezone.utc)
    assert (await queue.tick()).phase == "cycle_normal"


@pytest.mark.asyncio
async def test_resume_keeps_a_settle_a_restart_had_already_scheduled(tmp_path: Path) -> None:
    """Review R2: _restart_cycle clears current_run_id. A pause while the reset
    is held, then resume, used to reset at once and lose the rest of the settle."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    _write_run_timeline(
        runner, state.current_run_id,
        applied_at="2026-07-16T10:10:30Z", effect_ended_at="2026-07-16T10:20:00Z",
    )
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": False})
    clock.value = datetime(2026, 7, 16, 10, 21, tzinfo=timezone.utc)
    state = await queue.tick()
    assert state.expected_transition_at == "2026-07-16T10:50:00Z"
    assert state.current_run_id is None
    queue._pause(state, "operator halt")

    clock.value = datetime(2026, 7, 16, 10, 30, tzinfo=timezone.utc)
    resumed = await queue.resume()

    assert resumed.expected_transition_at == "2026-07-16T10:50:00Z"


@pytest.mark.asyncio
async def test_manual_run_is_refused_while_the_queue_restores_the_golden(
    tmp_path: Path, monkeypatch
) -> None:
    """Review R3: with the restore off the loop, a web run landed between the
    queue's busy check and its restore/injection."""
    import asyncio

    from httpx import ASGITransport, AsyncClient

    from app import main

    queue, runner, _, _, _ = _golden_queue(tmp_path, monkeypatch, delay=0.5)
    await queue.start()
    monkeypatch.setattr(main, "get_live_queue", lambda: queue)
    monkeypatch.setattr(main, "get_runner", lambda: runner)

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as client:
        tick = asyncio.create_task(queue.tick())
        await asyncio.sleep(0.1)
        response = await client.post("/api/scenarios/F01-R/run")
        state = await tick

    assert response.status_code == 409
    assert "live queue" in response.json()["detail"]
    assert runner.started == []
    assert state.phase == "cycle_normal"
    assert queue.injection_reserved is False


@pytest.mark.asyncio
async def test_manual_run_is_refused_between_the_buffer_gate_and_the_injection(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    import time

    from httpx import ASGITransport, AsyncClient

    from app import main

    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()  # -> cycle_buffer
    clock.value = state_expected(state)

    def slow_preflight(now, waited_sec, **_gate):
        time.sleep(0.4)
        return SimpleNamespace(is_clean=True, verdict="clean", checks=[])

    queue.preflight_probe = object()  # type: ignore[assignment]
    queue._evaluate_preflight = slow_preflight  # type: ignore[method-assign]
    queue._write_preflight = lambda run_id, verdict: None  # type: ignore[method-assign]
    monkeypatch.setattr(main, "get_live_queue", lambda: queue)
    monkeypatch.setattr(main, "get_runner", lambda: runner)

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as client:
        tick = asyncio.create_task(queue.tick())
        await asyncio.sleep(0.1)
        response = await client.post("/api/scenarios/F01-H/run")
        state = await tick

    assert response.status_code == 409
    assert runner.started == [("F01-R", "run")]  # only the queue's own injection
    assert state.phase == "running"


@pytest.mark.asyncio
async def test_worker_failure_pause_runs_off_the_event_loop(tmp_path: Path, monkeypatch) -> None:
    """Review residual: the worker's failure pause thaws the trainer over ssh."""
    queue, runner, _, _, _ = _golden_queue(tmp_path, monkeypatch, delay=0.4)
    await queue.start()
    queue.poll_interval_sec = 0

    async def failing_tick():
        raise RuntimeError("boom")

    queue.tick = failing_tick  # type: ignore[method-assign]

    _, beats = await _count_beats_during(queue._loop())

    assert queue.snapshot().phase == "paused"
    assert "queue worker failed" in queue.snapshot().reason
    assert beats >= 10, f"event loop was held during the failure pause (beats={beats})"


@pytest.mark.asyncio
async def test_failed_collector_start_unbinds_the_collector(tmp_path: Path) -> None:
    """Review residual: a start that fails on the loop must not leave an empty
    bundle bound to the next run."""

    class BrokenCollector(FakeTopologyCollector):
        def start(self) -> None:
            raise RuntimeError("no loop")

    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    queue.topology_collector_factory = lambda bundle_dir: BrokenCollector(bundle_dir)
    await queue.start()
    state = await queue.tick()  # cycle_reset on a worker thread, start on the loop
    assert state.phase == "cycle_normal"
    assert queue._topology_collector is None


@pytest.mark.asyncio
async def test_queue_waits_while_a_manual_run_prepares_its_capsule(tmp_path: Path, monkeypatch) -> None:
    """Review 2 N1 (the reverse of R3): a manual run preparing its capsule off
    the loop has passed the runner's gate but holds neither a run nor a lease.
    The queue's busy check did not see it and restored the golden meanwhile."""
    import asyncio
    import threading

    from app.coordinator import GlobalCoordinator
    from app.runner import ScenarioRunner
    from tests.test_controller_orchestration import (
        _controller_yaml,
        _runner_scenario,
        parse_controller,
    )

    script = tmp_path / "scenario.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    scenario = _runner_scenario(
        script, controller=parse_controller(_controller_yaml(mode="evaluation"))
    ).model_copy(update={"injection": {"profile_id": "p", "catalog_slug": "s"}})
    monkeypatch.setattr("app.runner.get_scenario", lambda _: scenario)
    real = ScenarioRunner(
        tmp_path, tmp_path / "logs", coordinator=GlobalCoordinator(tmp_path / "state.json")
    )
    release = threading.Event()
    entered = threading.Event()

    def blocking_prepare(run_id, **kwargs):
        entered.set()
        release.wait(5)
        raise RuntimeError("prepare refused")

    monkeypatch.setattr(real.artifact_store, "prepare_capsule", blocking_prepare)

    (tmp_path / "q").mkdir()
    queue, runner, _, _, _ = _golden_queue(tmp_path / "q", monkeypatch, delay=0)
    # The queue sees the real runner's start state through the same attribute.
    type(runner).is_starting = property(lambda self: real.is_starting)
    try:
        await queue.start()
        manual = asyncio.create_task(real.start(scenario.id, "run"))
        while not entered.is_set():
            await asyncio.sleep(0.01)

        state = await queue.tick()

        assert state.phase == "cycle_reset"
        assert queue._restore_runner.remotes == []  # no golden restore meanwhile
        release.set()
        with pytest.raises(RuntimeError, match="prepare refused"):
            await manual
        state = await queue.tick()
        assert state.phase == "cycle_normal"
    finally:
        del type(runner).is_starting


@pytest.mark.asyncio
async def test_manual_cleanup_is_refused_while_the_queue_restores_the_golden(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    from httpx import ASGITransport, AsyncClient

    from app import main

    queue, runner, _, _, _ = _golden_queue(tmp_path, monkeypatch, delay=0.5)
    await queue.start()
    monkeypatch.setattr(main, "get_live_queue", lambda: queue)
    monkeypatch.setattr(main, "get_runner", lambda: runner)

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://t") as client:
        tick = asyncio.create_task(queue.tick())
        await asyncio.sleep(0.1)
        response = await client.post("/api/scenarios/F01-R/cleanup")
        await tick

    assert response.status_code == 409
    assert runner.started == []



# ---------------------------------------------------------------------------
# Capture-only retry on resume (2026-11-13 CAPFIX, G2 F49-H: injection
# succeeded, capture failed three times on a PG permission error, and the only
# resume re-injected the scenario). 2026-11-16: the age limit comes from the
# retention (TTL) of the tables the capture takes, read through the capture
# script, not from a fixed 48h.
# ---------------------------------------------------------------------------
FAILURE = "capture command failed: pg_dump: error: query failed: ERROR:  permission denied for schema security"
DAY = 86400


def _retention(shortest_table="lucida_selfsystem.otel_traces_local", ttl=DAY, unreadable=()):
    return {
        "window_start": "2026-07-16T08:00:00Z",
        "window_end": "2026-07-16T10:45:00Z",
        "tables": [{"table": shortest_table, "ttl_seconds": ttl}] if shortest_table else [],
        "unreadable": list(unreadable),
        "shortest": {"table": shortest_table, "ttl_seconds": ttl} if shortest_table else None,
    }


async def _capture_failed_and_paused(tmp_path: Path, retention=None):
    queue, runner, coordinator, scheduler, clock = make_cycle_queue(tmp_path)
    queue.retention_calls = []

    def read(start, end):
        queue.retention_calls.append((start, end))
        value = retention if retention is not None else _retention()
        if isinstance(value, Exception):
            raise value
        return value

    queue._capture_retention = read  # type: ignore[method-assign]
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()  # -> cooldown
    clock.value = state_expected(state)
    state = await queue.tick()  # -> waiting_capture
    assert state.phase == "waiting_capture"
    scheduler.jobs[run_id].status = "failed"
    scheduler.jobs[run_id].failure = FAILURE
    state = await queue.tick()
    assert state.phase == "paused"
    assert state.paused_from_phase == "waiting_capture"
    assert state.reason == f"capture failed: {run_id}: {FAILURE}"
    return queue, runner, scheduler, clock, state


@pytest.mark.asyncio
async def test_resume_after_a_failed_capture_retries_only_that_capture(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    run_id = paused.current_run_id
    phases = runner.artifact_store.root / run_id / "phases.json"
    phases_bytes = phases.read_bytes()
    started = list(runner.started)
    clock.value = datetime(2026, 7, 16, 14, 0, tzinfo=timezone.utc)

    state = await queue.resume()

    assert state.phase == "waiting_capture"
    assert scheduler.rearmed == [run_id]
    assert runner.started == started  # nothing re-injected
    assert (state.current_run_id, state.current_scenario_id) == (run_id, "F01-R")
    assert state.next_index == 0
    for field in ("cycle_started_at", "cycle_buffer_started_at", "cycle_golden_id", "cycle_decoys"):
        assert getattr(state, field) == getattr(paused, field), field
    assert state.pending_retry_capture_run_id == run_id
    assert state.expected_transition_at is None
    # The retry exports the window of the first attempts: phases.json is untouched,
    # and the retention is read for exactly that window.
    assert phases.read_bytes() == phases_bytes
    doc = json.loads(phases_bytes)
    assert (doc["capture_start"], doc["capture_end"]) == ("2026-07-16T08:00:00Z", "2026-07-16T10:45:00Z")
    assert queue.retention_calls == [("2026-07-16T08:00:00Z", "2026-07-16T10:45:00Z")]
    assert state.reason == (
        f"resumed: capture-only retry of {run_id} over the unchanged window "
        "2026-07-16T08:00:00Z..2026-07-16T10:45:00Z, possible only while 119 still holds it: "
        "window start 6.0h old, shortest retention lucida_selfsystem.otel_traces_local 24.0h minus 6h margin "
        f"= limit 18.0h; last failure: {FAILURE}"
    )

    scheduler.jobs[run_id].status = "completed"
    (runner.artifact_store.root / run_id / "capture-complete.json").write_text("{}\n", encoding="utf-8")
    state = await queue.tick()
    assert state.phase == "cycle_reset"
    assert state.next_index == 1
    assert state.completed_run_ids == [run_id]
    assert state.pending_retry_capture_run_id is None
    assert json.loads((runner.artifact_store.root / run_id / "clean-window-excused.json").read_text())[
        "reason"] == "cycle-complete"


@pytest.mark.asyncio
async def test_a_failed_capture_retry_pauses_as_a_retry_failure_and_can_be_retried_again(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    run_id = paused.current_run_id
    await queue.resume()
    scheduler.jobs[run_id].status = "failed"
    scheduler.jobs[run_id].failure = "capture command failed: still broken"
    state = await queue.tick()
    assert state.phase == "paused"
    assert state.reason == f"capture retry failed: {run_id}: capture command failed: still broken"

    state = await queue.resume()
    assert state.phase == "waiting_capture"
    assert scheduler.rearmed == [run_id, run_id]


@pytest.mark.asyncio
async def test_resume_re_injects_when_the_window_is_older_than_the_shortest_ttl_allows(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    run_id = paused.current_run_id
    # Window start 08:00; shortest TTL 1 day less 6h margin = 18h. One second past it.
    clock.value = datetime(2026, 7, 17, 2, 0, 1, tzinfo=timezone.utc)

    state = await queue.resume()

    assert state.phase == "cycle_reset"
    assert getattr(scheduler, "rearmed", []) == []
    assert state.current_run_id is None
    assert state.pending_retry_capture_run_id is None
    assert state.reason.startswith(
        f"capture-only retry refused for {run_id}: window start 2026-07-16T08:00:00Z is 18.0h old, "
        "past the shortest retention lucida_selfsystem.otel_traces_local 24.0h minus 6h margin = limit 18.0h, "
        f"so its oldest rows may be gone (last failure: {FAILURE}); re-injecting"
    )


@pytest.mark.asyncio
async def test_resume_retries_the_capture_right_up_to_the_ttl_limit(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    clock.value = datetime(2026, 7, 17, 2, 0, 0, tzinfo=timezone.utc)
    state = await queue.resume()
    assert state.phase == "waiting_capture"


@pytest.mark.asyncio
async def test_a_longer_shortest_ttl_allows_an_older_window(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(
        tmp_path, retention=_retention("lucida.otel_traces_local", 3 * DAY))
    clock.value = datetime(2026, 7, 18, 8, 0, 0, tzinfo=timezone.utc)  # 48h: inside 72h - 6h
    state = await queue.resume()
    assert state.phase == "waiting_capture"
    assert "shortest retention lucida.otel_traces_local 72.0h minus 6h margin = limit 66.0h" in state.reason


@pytest.mark.asyncio
async def test_unreadable_table_retention_refuses_and_names_the_tables(tmp_path: Path) -> None:
    unreadable = [{"table": f"lucida.t{i}", "error": "TTL 계산 실패: Code: 62"} for i in range(4)]
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(
        tmp_path, retention=_retention(unreadable=unreadable))
    run_id = paused.current_run_id
    clock.value = datetime(2026, 7, 16, 9, 0, tzinfo=timezone.utc)  # young window: still refused
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert getattr(scheduler, "rearmed", []) == []
    assert state.reason.startswith(
        f"capture-only retry refused for {run_id}: window start 2026-07-16T08:00:00Z is 1.0h old; "
        "retention of 4 captured table(s) could not be read: lucida.t0 (TTL 계산 실패: Code: 62), "
        "lucida.t1 (TTL 계산 실패: Code: 62), lucida.t2 (TTL 계산 실패: Code: 62) and 1 more "
        f"(last failure: {FAILURE}); re-injecting"
    )


@pytest.mark.asyncio
async def test_failed_retention_check_falls_back_to_the_constant_limit(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(
        tmp_path, retention=RuntimeError("unknown argument: --retention-check"))
    run_id = paused.current_run_id
    clock.value = datetime(2026, 7, 16, 20, 0, 0, tzinfo=timezone.utc)  # 12h: inside the fallback
    state = await queue.resume()
    assert state.phase == "waiting_capture"
    assert ("window start 12.0h old, retention check failed (RuntimeError: unknown argument: --retention-check), "
            "within the fallback limit 12h; last failure") in state.reason


@pytest.mark.asyncio
async def test_failed_retention_check_refuses_past_the_constant_limit(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(
        tmp_path, retention=RuntimeError("clickhouse unreachable"))
    run_id = paused.current_run_id
    clock.value = datetime(2026, 7, 16, 20, 0, 1, tzinfo=timezone.utc)
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert state.reason.startswith(
        f"capture-only retry refused for {run_id}: window start 2026-07-16T08:00:00Z is 12.0h old, "
        "retention check failed (RuntimeError: clickhouse unreachable), past the fallback limit 12h "
        f"(last failure: {FAILURE}); re-injecting"
    )


@pytest.mark.asyncio
async def test_no_ttl_on_any_captured_table_is_still_bounded_by_victoriametrics(tmp_path: Path) -> None:
    # 6회차(재리뷰 하 5): CH 표에 TTL 이 없어도 VictoriaMetrics 보존(기본 7일) 에서 여유를 뺀 162h 가 상한이다.
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(
        tmp_path, retention=_retention(shortest_table=None))
    clock.value = datetime(2026, 7, 23, 2, 0, tzinfo=timezone.utc)  # 162.0h
    state = await queue.resume()
    assert state.phase == "waiting_capture"
    assert ("window start 162.0h old, shortest retention victoriametrics retention 168.0h minus 6h margin = "
            "limit 162.0h (no captured ClickHouse table has a TTL);") in state.reason


@pytest.mark.asyncio
async def test_no_ttl_past_the_victoriametrics_retention_re_injects(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(
        tmp_path, retention=_retention(shortest_table=None))
    clock.value = datetime(2026, 7, 23, 2, 0, 1, tzinfo=timezone.utc)
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert "past the shortest retention victoriametrics retention 168.0h" in state.reason


@pytest.mark.asyncio
async def test_victoriametrics_retention_caps_a_longer_clickhouse_ttl(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(
        tmp_path, retention=_retention("lucida.syslog_local", 90 * DAY))
    clock.value = datetime(2026, 7, 26, 8, 0, tzinfo=timezone.utc)  # 240h: CH 90일 안이지만 VM 7일 밖
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert "past the shortest retention victoriametrics retention 168.0h minus 6h margin = limit 162.0h" in state.reason


@pytest.mark.asyncio
async def test_resume_with_bad_run_evidence_restarts_the_cycle_instead(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    queue._controller_evidence_error = lambda _: "controller aborted"  # type: ignore[method-assign]
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert getattr(scheduler, "rearmed", []) == []
    assert queue.retention_calls == []
    assert state.reason is None or "capture-only" not in state.reason


@pytest.mark.asyncio
async def test_resume_retry_freezes_the_trainer_for_the_capture(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    calls = []
    queue._freeze_trainer = lambda: calls.append("freeze")  # type: ignore[method-assign]
    await queue.resume()
    assert calls == ["freeze"]


@pytest.mark.asyncio
async def test_resume_retry_is_refused_if_the_trainer_cannot_be_frozen(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)

    def broken() -> None:
        raise RuntimeError("restore --freeze failed")

    queue._freeze_trainer = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="freeze failed"):
        await queue.resume()
    assert queue.snapshot().phase == "paused"
    assert getattr(scheduler, "rearmed", []) == []


# 2회차(리뷰 하): 살아남은 변이 RM1, RM2, RM3, RM6 을 잡는 단언과 멈춘 이유로 좁히기.
@pytest.mark.asyncio
async def test_a_failed_rearm_thaws_the_trainer_it_froze(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    calls = []
    queue._freeze_trainer = lambda: calls.append("freeze")  # type: ignore[method-assign]
    queue._thaw_trainer = lambda: calls.append("thaw")  # type: ignore[method-assign]

    def broken(run_id):
        raise RuntimeError("only a failed capture job can be re-armed")

    scheduler.rearm = broken
    with pytest.raises(RuntimeError, match="re-armed"):
        await queue.resume()
    assert calls == ["freeze", "thaw"]
    assert queue.snapshot().phase == "paused"


@pytest.mark.asyncio
async def test_without_phases_json_the_window_is_the_jobs_own(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    run_id = paused.current_run_id
    (runner.artifact_store.root / run_id / "phases.json").unlink()
    scheduler.jobs[run_id].capture_start = "2026-07-16T10:00:00Z"
    scheduler.jobs[run_id].capture_end = "2026-07-16T10:35:00Z"
    clock.value = datetime(2026, 7, 16, 14, 0, tzinfo=timezone.utc)
    state = await queue.resume()
    assert state.phase == "waiting_capture"
    assert queue.retention_calls == [("2026-07-16T10:00:00Z", "2026-07-16T10:35:00Z")]
    assert "over the unchanged window 2026-07-16T10:00:00Z..2026-07-16T10:35:00Z" in state.reason
    assert "window start 4.0h old" in state.reason


@pytest.mark.asyncio
async def test_with_capture_off_resume_restarts_the_cycle(tmp_path: Path, monkeypatch) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    monkeypatch.setattr("app.live_queue.capture_enabled", lambda: False)
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert getattr(scheduler, "rearmed", []) == []
    assert queue.retention_calls == []


@pytest.mark.asyncio
async def test_a_refused_second_retry_clears_the_retry_marker(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    run_id = paused.current_run_id
    await queue.resume()  # retry 1
    scheduler.jobs[run_id].status = "failed"
    scheduler.jobs[run_id].failure = "capture command failed: still broken"
    state = await queue.tick()
    assert state.phase == "paused" and state.pending_retry_capture_run_id == run_id
    clock.value = datetime(2026, 7, 17, 3, 0, tzinfo=timezone.utc)  # past 18h
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert state.pending_retry_capture_run_id is None
    assert state.reason.startswith(f"capture-only retry refused for {run_id}")


@pytest.mark.asyncio
async def test_a_pause_outside_the_capture_wait_does_not_become_a_capture_retry(tmp_path: Path) -> None:
    # 리뷰 하: the capture job runs on its own from t2+20m, inside the 30m cooldown.
    # A pause taken during the cooldown for another reason must not turn into a
    # capture-only retry just because the job meanwhile failed.
    queue, runner, coordinator, scheduler, clock = make_cycle_queue(tmp_path)
    queue._capture_retention = lambda s, e: _retention()  # type: ignore[method-assign]
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()  # -> cooldown
    assert state.phase == "cycle_cooldown"
    paused = queue._pause(state, "DIRTY coordinator state blocks the live queue")
    assert paused.paused_from_phase == "cycle_cooldown"
    scheduler.jobs[run_id].status = "failed"
    scheduler.jobs[run_id].failure = FAILURE
    state = await queue.resume()
    assert state.phase == "cycle_reset"
    assert getattr(scheduler, "rearmed", []) == []


@pytest.mark.asyncio
async def test_a_pause_from_an_older_runner_counts_only_with_the_capture_reason(tmp_path: Path) -> None:
    queue, runner, scheduler, clock, paused = await _capture_failed_and_paused(tmp_path)
    run_id = paused.current_run_id
    legacy = paused.model_copy(update={"paused_from_phase": None})
    queue._write(legacy)
    state = await queue.resume()
    assert state.phase == "waiting_capture"  # the capture tick's reason marks it

    (tmp_path / "other").mkdir()
    queue2, runner2, scheduler2, clock2, paused2 = await _capture_failed_and_paused(tmp_path / "other")
    queue2._write(paused2.model_copy(update={"paused_from_phase": None, "reason": "operator halt"}))
    state = await queue2.resume()
    assert state.phase == "cycle_reset"
    assert getattr(scheduler2, "rearmed", []) == []


def test_capture_retention_runs_the_trusted_capture_script(tmp_path: Path, monkeypatch) -> None:
    queue, runner, coordinator, scheduler, clock = make_cycle_queue(tmp_path)
    seen = []

    def run(argv, **kwargs):
        seen.append((argv, kwargs.get("timeout")))
        return subprocess.CompletedProcess(argv, 0, json.dumps(_retention()), "")

    monkeypatch.setattr("app.live_queue.subprocess.run", run)
    queue.required_paths["capture_script"] = Path("/opt/lucida/capture-eval-case.sh")
    doc = queue._capture_retention("2026-07-16T08:00:00Z", "2026-07-16T10:45:00Z")
    assert doc["shortest"]["ttl_seconds"] == DAY
    assert seen == [(["/opt/lucida/capture-eval-case.sh", "--retention-check", "--window-start",
                      "2026-07-16T08:00:00Z", "--window-end", "2026-07-16T10:45:00Z"], 300)]

    monkeypatch.setattr("app.live_queue.subprocess.run",
                        lambda argv, **k: subprocess.CompletedProcess(argv, 2, "", "die: unknown argument"))
    with pytest.raises(RuntimeError, match="unknown argument"):
        queue._capture_retention("a", "b")
    monkeypatch.setattr("app.live_queue.subprocess.run",
                        lambda argv, **k: subprocess.CompletedProcess(argv, 0, "{}", ""))
    with pytest.raises(RuntimeError, match="no table list"):
        queue._capture_retention("a", "b")


def _archive_facts(tmp_path: Path, at: datetime, *, rows: int = 2_080_000) -> Path:
    state = tmp_path / "petition-archive"
    state.mkdir(exist_ok=True)
    stamp = at.strftime("%Y-%m-%dT%H:%M:%SZ")
    last_ok = (at - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (state / "last.json").write_text(json.dumps({
        "host": "db01", "at": stamp,
        "db": {"rows": {"petition": rows, "petition_history": rows * 3}, "archive_runs": [], "last_archive_ok": last_ok},
        "rows_limit": {"limit": 2_304_560, "keep_rows": 2_000_000, "design_daily_writes": 121_824, "days": 2.5},
        "archive_schedule": {"timer": "02:20", "window_end": "05:00", "zone": "Asia/Seoul", "timer_zone": "Asia/Seoul"},
    }), encoding="utf-8")
    return state


@pytest.mark.asyncio
async def test_cycle_buffer_gate_does_not_inject_when_the_archive_state_blocks(tmp_path: Path) -> None:
    """The cycle queue runs readiness only at start and resume; the archive state is checked again
    at the buffer gate so no injection starts on a drifting civil-petition baseline (Q22 addendum 2)."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    queue.archive_state_dir = _archive_facts(tmp_path, clock.value)
    await queue.start()
    state = await queue.tick()  # cycle_reset -> cycle_normal
    clock.value = state_expected(state)
    state = await queue.tick()  # -> cycle_buffer
    assert state.phase == "cycle_buffer"
    clock.value = state_expected(state)
    _archive_facts(tmp_path, clock.value, rows=2_304_561)
    state = await queue.tick()
    assert state.phase == "paused"
    assert ARCHIVE_STATE_CHECK_NAME in (state.reason or "")
    assert "2304561 > 2304560" in (state.reason or "")
    assert runner.started == []


@pytest.mark.asyncio
async def test_cycle_buffer_gate_names_the_archive_check_that_failed_with_its_own_words(tmp_path: Path) -> None:
    """Review rv-st4r M1 (its probe): when only S's dbsvr01 archive falls behind, the buffer gate stops the cycle
    with S's check name and S's detail, not T's name with an empty detail; with both failing, both are named."""
    from app.live_queue import ARCHIVE_STATE_SMS_CHECK_NAME

    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    (tmp_path / "t").mkdir()
    (tmp_path / "s").mkdir()
    queue.archive_state_dir = _archive_facts(tmp_path / "t", clock.value)
    queue.sms_archive_state_dir = _archive_facts(tmp_path / "s", clock.value)
    await queue.start()
    state = await queue.tick()  # cycle_reset -> cycle_normal
    clock.value = state_expected(state)
    state = await queue.tick()  # -> cycle_buffer
    clock.value = state_expected(state)
    _archive_facts(tmp_path / "t", clock.value)
    _archive_facts(tmp_path / "s", clock.value, rows=2_304_561)
    state = await queue.tick()
    assert state.phase == "paused" and runner.started == []
    reason = state.reason or ""
    assert reason.startswith(f"operational readiness failed: {ARCHIVE_STATE_SMS_CHECK_NAME} (")
    assert f"{ARCHIVE_STATE_SMS_CHECK_NAME}: petition rows 2304561 > 2304560" in reason
    assert f"{ARCHIVE_STATE_CHECK_NAME}:" not in reason and f"{ARCHIVE_STATE_CHECK_NAME} " not in reason
    # Both behind: both named, each with its own words.
    _archive_facts(tmp_path / "t", clock.value, rows=2_400_000)
    _archive_facts(tmp_path / "s", clock.value, rows=2_304_561)
    paused = queue._cycle_buffer_gate(queue.snapshot(), "F01-R")[0]
    assert f"{ARCHIVE_STATE_CHECK_NAME}, {ARCHIVE_STATE_SMS_CHECK_NAME} (" in (paused.reason or "")
    assert "petition rows 2400000 > 2304560" in paused.reason and "petition rows 2304561 > 2304560" in paused.reason


@pytest.mark.asyncio
async def test_cycle_buffer_gate_does_not_inject_while_a_domain_pod_is_not_ready(tmp_path: Path) -> None:
    """v4 ORAFIX (Q25 answer 2, review H1): judged at the buffer gate right before the injection (the
    normal lead-in may roll decoys; the injection itself takes pods down on purpose). The buffer is
    held while the pods are not Ready and the queue pauses only past the grace."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    answers = ["1 of 7 app pods not Ready: rca-testbed-banking/testbed-oracle-0(CrashLoopBackOff)"]
    calls = []
    queue.domain_pods_probe = lambda: calls.append(1) or answers[0]
    await queue.start()
    state = await queue.tick()  # cycle_reset -> cycle_normal
    clock.value = state_expected(state)
    state = await queue.tick()  # -> cycle_buffer
    assert state.phase == "cycle_buffer" and calls == []
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer" and runner.started == [] and len(calls) == 1
    # Ticks come every few seconds; the held gate is asked again every 31s here until 3 minutes.
    while state.phase != "paused" and len(calls) < 10:
        clock.value += timedelta(seconds=31)
        state = await queue.tick()
    assert state.phase == "paused" and runner.started == [] and len(calls) == 7
    assert "not Ready for 186s" in (state.reason or "")
    assert DOMAIN_PODS_CHECK_NAME in (state.reason or "")
    assert "testbed-oracle-0(CrashLoopBackOff)" in (state.reason or "") and "limit 180s" in (state.reason or "")
    answers[0] = None
    await queue.resume()
    state = await queue.tick()
    for _ in range(4):
        if state.phase == "running":
            break
        clock.value = state_expected(state)
        state = await queue.tick()
    assert state.phase == "running" and len(runner.started) == 1


@pytest.mark.asyncio
async def test_cycle_hold_before_a_restart_does_not_shorten_the_next_grace(tmp_path: Path) -> None:
    """Review rv-orafix R2-M1, cycle path: held at one buffer end, the cycle restarts (the next buffer
    end is two hours later); one not-Ready answer there is a new hold, not an immediate pause."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    answers = ["1 of 31 app pods not Ready: rca-testbed-commerce/testbed-order-1(Running)"]
    queue.domain_pods_probe = lambda: answers[0]
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer" and queue._domain_pods_since == clock.value
    state = queue._restart_cycle(state, "decoy rollout did not settle")
    for _ in range(4):
        clock.value = state_expected(state)
        state = await queue.tick()
        if state.phase == "cycle_buffer" and queue._domain_pods_looked == clock.value:
            break
    assert state.phase == "cycle_buffer" and runner.started == [], state.phase
    assert queue._domain_pods_since == clock.value


@pytest.mark.asyncio
async def test_cycle_buffer_gate_holds_through_a_brief_not_ready(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    answers = iter(["1 of 31 app pods not Ready: rca-testbed-commerce/testbed-order-1(Running)", None])
    queue.domain_pods_probe = lambda: next(answers)
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer" and runner.started == []
    clock.value += timedelta(seconds=31)
    state = await queue.tick()
    assert state.phase == "running" and len(runner.started) == 1


@pytest.mark.asyncio
async def test_cycle_buffer_gate_does_not_inject_while_the_purge_marker_stands(tmp_path: Path) -> None:
    """Review rv-orafix M1: the cycle queue does not run readiness() between scenarios, so the buffer
    gate reads oracle-maintenance's PURGE_FAILED itself."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    state_dir = tmp_path / "oracle-capacity"
    state_dir.mkdir()
    (state_dir / "last.json").write_text(json.dumps(
        {"measured_at": clock.value.strftime("%Y-%m-%dT%H:%M:%SZ"), "check_period_hours": 6}), encoding="utf-8")
    queue.oracle_check_state_dir = state_dir
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    clock.value = state_expected(state)
    (state_dir / "PURGE_FAILED").write_text(
        "2026-07-16T10:23:01Z purge failed: in testbed-oracle-0: error: container not found (\"oracle\") "
        "(2 attempts)\n", encoding="utf-8")
    state = await queue.tick()
    assert state.phase == "paused" and runner.started == []
    assert "oracle_maintenance_check" in (state.reason or "")
    assert "PURGE_FAILED 2026-07-16T10:23:01Z purge failed" in (state.reason or "")
    with pytest.raises(RuntimeError, match="oracle_maintenance_check"):
        await queue.resume()
    (state_dir / "PURGE_FAILED").unlink()
    assert (await queue.resume()).phase != "paused"


@pytest.mark.asyncio
async def test_cycle_buffer_gate_reads_the_same_oracle_signals_as_readiness(tmp_path: Path) -> None:
    """ORAFIX round 3 (command session decision): the buffer gate blocks on the same Oracle check signals
    readiness() blocks a v2 injection start on: ALERT and a stale result as well as PURGE_FAILED."""
    for case in ("alert", "stale", "fresh"):
        base = tmp_path / case
        base.mkdir()
        queue, runner, _, _, clock = make_cycle_queue(base)
        state_dir = base / "oracle-capacity"
        state_dir.mkdir()

        def last(at):
            (state_dir / "last.json").write_text(json.dumps(
                {"measured_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "check_period_hours": 6}), encoding="utf-8")

        last(clock.value)
        queue.oracle_check_state_dir = state_dir
        await queue.start()
        state = await queue.tick()
        clock.value = state_expected(state)
        state = await queue.tick()
        clock.value = state_expected(state)
        if case == "alert":
            (state_dir / "ALERT").write_text("2026-07-16T10:07:01Z seed accounts: 1 below 150000\n", encoding="utf-8")
        elif case == "stale":
            last(clock.value - timedelta(hours=13, minutes=1))
        state = await queue.tick()
        # The gate gives the same verdict readiness() gives for the same directory.
        readiness = queue.readiness()
        if case == "fresh":
            assert readiness.checks["oracle_maintenance_check"] is True
            assert state.phase == "running" and len(runner.started) == 1
            continue
        assert readiness.checks["oracle_maintenance_check"] is False
        assert state.phase == "paused" and runner.started == [], case
        assert state.reason == (
            "operational readiness failed: oracle_maintenance_check "
            f"(oracle_maintenance_check: {readiness.details['oracle_maintenance_check']})"
        ), case
        expected = "ALERT 2026-07-16T10:07:01Z seed accounts: 1 below 150000" if case == "alert" else "stale"
        assert expected in (state.reason or ""), case


@pytest.mark.asyncio
async def test_cycle_injection_records_the_archive_state_it_started_on(tmp_path: Path) -> None:
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    queue.archive_state_dir = _archive_facts(tmp_path, clock.value)
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    clock.value = state_expected(state)
    _archive_facts(tmp_path, clock.value)
    state = await queue.tick()
    assert state.phase == "running"
    recorded = json.loads((runner.artifact_store.root / state.current_run_id / "archive_state.json").read_text())
    assert recorded["passes"] is True and recorded["facts"]["host"] == "db01"


# --- VM testbed (civil-petition) at the buffer gate (spec-testbed-vm-3tier §6-4, §6-6) ---------------------------

class _ObsProbe:
    def __init__(self, obs: dict) -> None:
        self.obs = dict(obs)
        self.calls = 0

    def collect(self, *, now):
        self.calls += 1
        return dict(self.obs)


def _vm_cycle_queue(tmp_path: Path):
    queue, runner, coordinator, scheduler, clock = make_cycle_queue(tmp_path)
    document = json.loads(runner.scenario_metadata_path.read_text())
    for entry in document["scenarios"].values():
        entry["domain"] = "civil-petition"
    runner.scenario_metadata_path.write_text(json.dumps(document), encoding="utf-8")
    return queue, runner, coordinator, scheduler, clock


@pytest.mark.asyncio
async def test_cycle_buffer_gate_judges_a_vm_domain_scenario_on_its_own_signals(tmp_path: Path) -> None:
    from tests.test_preflight import VM_CLEAN

    queue, runner, _, _, clock = _vm_cycle_queue(tmp_path)
    default = _ObsProbe({})  # would raise in build_preflight_checks if it were used
    vm_probe = _ObsProbe(VM_CLEAN)
    queue.preflight_probe = default
    queue.domain_preflight_probes = {"civil-petition": vm_probe}
    pods = []
    # The pods gate holds this domain too (review rv-t4r3 M3); here every pod is Ready.
    queue.domain_pods_probe = lambda: pods.append(1) or None
    queue.vm_domain_state = lambda: None
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    assert vm_probe.calls == 1 and default.calls == 0 and pods == [1]
    verdict = json.loads((runner.artifact_store.root / state.current_run_id / "preflight.json").read_text())
    assert verdict["verdict"] == "clean"
    assert "tunnel_load_mbps" in {check["name"] for check in verdict["checks"]}


@pytest.mark.asyncio
async def test_cycle_buffer_gate_pauses_on_vm_drift_and_restarts_on_a_dirty_vm_gate(tmp_path: Path) -> None:
    from app.live_queue import VM_DOMAIN_STATE_CHECK_NAME
    from tests.test_preflight import VM_CLEAN

    queue, runner, _, _, clock = _vm_cycle_queue(tmp_path)
    vm_probe = _ObsProbe(VM_CLEAN)
    queue.domain_preflight_probes = {"civil-petition": vm_probe}
    answers = ["loadgen loadgen.service inactive"]
    queue.vm_domain_state = lambda: answers[0]
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer"
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "paused" and runner.started == [] and vm_probe.calls == 0
    assert f"{VM_DOMAIN_STATE_CHECK_NAME}: loadgen loadgen.service inactive" in (state.reason or "")

    # A dirty VM gate (a management connection reopened 10 minutes ago) restarts the cycle like any dirty gate.
    answers[0] = None
    vm_probe.obs = {**VM_CLEAN, "mgmt_ssh_settle_sec": 600}
    await queue.resume()
    reasons = []
    for _ in range(8):
        state = await queue.tick()
        reasons.append(state.reason or "")
        if vm_probe.calls:
            break
        clock.value = max(clock.value, state_expected(state))
    assert vm_probe.calls == 1 and runner.started == []
    assert state.phase == "cycle_reset", state.phase
    assert "mgmt_ssh_settle_sec=600 (fail, gte 1800)" in reasons[-1], reasons


def _proc(ten, twenty=None):
    """A 2026-12-24 procedure record: ten = (lost, max_ms) of 10 pings, twenty = (lost, max_ms) of 20 or None."""
    rounds = {
        "ten": {"sent": 10.0, "lost": float(ten[0]), "max_ms": ten[1]},
        "twenty": None if twenty is None else {"sent": 20.0, "lost": float(twenty[0]), "max_ms": twenty[1]},
    }
    deciding = twenty if twenty is not None else ten
    return {**rounds, "tunnel_ping_lost": float(deciding[0]), "tunnel_ping_max_ms": float(deciding[1])}


class _TunnelProbe(_ObsProbe):
    """A VM probe whose collect leaves ``first`` as its tunnel procedure record and whose delayed recheck answers
    ``rechecks`` in order (a procedure record or an error)."""

    def __init__(self, obs: dict, first, rechecks) -> None:
        super().__init__(obs)
        self.first = first
        self.last_tunnel_ping = None
        self.last_recheck = None
        self.rechecks = list(rechecks)
        self.recheck_calls = 0
        self.reuse_calls = 0
        # Called right before the recollect (reuse_tunnel_recheck): lets a test change the other rows meanwhile.
        self.before_recollect = None
        self.nows: list = []

    def collect(self, *, now, reuse_tunnel_recheck=False):
        self.nows.append(now)
        if not reuse_tunnel_recheck:
            self.last_tunnel_ping = self.first
            return super().collect(now=now)
        self.reuse_calls += 1
        if self.before_recollect is not None:
            self.before_recollect(self)
        self.calls += 1
        self.last_tunnel_ping = self.last_recheck
        return {
            **self.obs,
            "tunnel_ping_lost": self.last_recheck["tunnel_ping_lost"],
            "tunnel_ping_max_ms": self.last_recheck["tunnel_ping_max_ms"],
        }

    def recheck_tunnel_ping(self):
        self.recheck_calls += 1
        answer = self.rechecks.pop(0)
        if isinstance(answer, Exception):
            raise answer
        self.last_recheck = answer
        return answer


def _tunnel_queue(tmp_path: Path, obs: dict, first, rechecks):
    queue, runner, _, _, clock = _vm_cycle_queue(tmp_path)
    probe = _TunnelProbe(obs, first, rechecks)
    queue.domain_preflight_probes = {"civil-petition": probe}
    queue.domain_pods_probe = lambda: None
    queue.vm_domain_state = lambda: None
    waits: list[float] = []
    queue._sleep = waits.append  # type: ignore[method-assign]
    return queue, runner, clock, probe, waits


async def _tick_to_buffer_end(queue, clock):
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    clock.value = state_expected(state)
    state = await queue.tick()  # -> cycle_buffer
    assert state.phase == "cycle_buffer"
    clock.value = state_expected(state)
    return await queue.tick()  # buffer end gate


# 12-29 16:49 F82-R: the first 10 lost some, the 20 at once lost 2 (tunnel_ping_lost=2), open_incidents=4 beside it.
_FIRST_LOST_2 = _proc((1, 40.0), (2, 3.0))


@pytest.mark.asyncio
async def test_buffer_gate_does_not_wait_when_the_tunnel_ping_passes(tmp_path: Path) -> None:
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "tunnel_ping_lost": 1}, _proc((1, 4.0), (1, 4.0)), []
    )
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "running" and waits == [] and probe.recheck_calls == 0
    preflight = json.loads((runner.artifact_store.root / state.current_run_id / "preflight.json").read_text())
    assert "tunnel_ping_recheck" not in preflight


@pytest.mark.asyncio
async def test_buffer_gate_reruns_the_tunnel_procedure_once_and_injects_when_it_passes(tmp_path: Path) -> None:
    """User decision 2026-12-29, shape tb-master 2026-12-30: a failing tunnel_ping_lost waits
    TUNNEL_PING_RECHECK_DELAY_SEC and runs the 2026-12-24 procedure once more; a passing recheck decides the tunnel
    rows, and both rounds (each 10 and 20 pings) are kept in preflight.json."""
    from app.live_queue import TUNNEL_PING_RECHECK_DELAY_SEC
    from tests.test_preflight import VM_CLEAN

    assert 60 <= TUNNEL_PING_RECHECK_DELAY_SEC <= 120
    recheck = _proc((2, 9.0), (1, 2.5))
    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "tunnel_ping_lost": 2, "tunnel_ping_max_ms": 3.0}, _FIRST_LOST_2, [recheck]
    )
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "running", state.reason
    # tb-master 2026-12-30: a passing recheck collects every other row again, with no new tunnel read.
    assert waits == [TUNNEL_PING_RECHECK_DELAY_SEC] and probe.recheck_calls == 1
    assert probe.calls == 2 and probe.reuse_calls == 1
    preflight = json.loads((runner.artifact_store.root / state.current_run_id / "preflight.json").read_text())
    assert preflight["verdict"] == "clean"
    checks = {check["name"]: check for check in preflight["checks"]}
    assert checks["tunnel_ping_lost"]["value"] == 1 and checks["tunnel_ping_lost"]["pass"] is True
    assert checks["tunnel_ping_max_ms"]["value"] == 2.5
    at = clock.value.strftime("%Y-%m-%dT%H:%M:%SZ")  # the test sleep does not move the clock
    first_values = {**VM_CLEAN, "tunnel_ping_lost": 2, "tunnel_ping_max_ms": 3.0}
    assert preflight["tunnel_ping_recheck"] == {
        "first": {**_FIRST_LOST_2, "at": at, "observations": first_values},
        "delay_sec": TUNNEL_PING_RECHECK_DELAY_SEC,
        "recheck": {**recheck, "at": at},
        "passed": True,
        "recollect": {"at": at, "observations": {**first_values, "tunnel_ping_lost": 1.0, "tunnel_ping_max_ms": 2.5}},
    }


@pytest.mark.asyncio
async def test_buffer_gate_restarts_with_both_rounds_when_the_tunnel_recheck_fails_too(tmp_path: Path) -> None:
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "tunnel_ping_lost": 2, "tunnel_ping_max_ms": 3.0}, _FIRST_LOST_2,
        [_proc((2, 4.0), (3, 4.5))],
    )
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "cycle_reset" and runner.started == []
    assert len(waits) == 1 and probe.recheck_calls == 1
    assert "preflight not clean at buffer end (dirty): tunnel_ping_lost=2 (fail, lte 1)" in state.reason
    assert (
        "tunnel ping recheck: first lost 1 of 10 max_ms 40, then lost 2 of 20 max_ms 3 "
        "(tunnel_ping_lost=2 tunnel_ping_max_ms=3); after 90s "
        "recheck lost 2 of 10 max_ms 4, then lost 3 of 20 max_ms 4.5 "
        "(tunnel_ping_lost=3 tunnel_ping_max_ms=4.5) (fail)"
    ) in state.reason
    assert json.loads(queue.state_path.read_text())["reason"] == state.reason


@pytest.mark.asyncio
async def test_buffer_gate_restarts_when_the_tunnel_recheck_read_fails(tmp_path: Path) -> None:
    """A recheck that cannot read the tunnel proves nothing: the first failure stands (restart, not a pause)."""
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "tunnel_ping_lost": 3}, _proc((4, 4.0), (3, 4.0)), [RuntimeError("66 helper timed out")]
    )
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "cycle_reset" and runner.started == []
    assert "tunnel_ping_lost=3 (fail, lte 1)" in state.reason
    assert "after 90s read failed (RuntimeError: 66 helper timed out)" in state.reason


def _sweep_queue(tmp_path: Path, monkeypatch, *, tunnel_after_sweep):
    """16:49 F82-R: open_incidents=4 and tunnel_ping_lost=2 (20 pings) together; the late recheck passes. The sweep
    closes the incidents and the collect after it reads the tunnel as ``tunnel_after_sweep`` (a procedure record)."""
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "open_incidents": 4, "tunnel_ping_lost": 2}, _FIRST_LOST_2, [_proc((0, 2.0))]
    )
    closed = []

    def close_open_incidents():
        closed.append(True)
        probe.obs["open_incidents"] = 0
        probe.obs["tunnel_ping_lost"] = tunnel_after_sweep["tunnel_ping_lost"]
        probe.obs["tunnel_ping_max_ms"] = tunnel_after_sweep["tunnel_ping_max_ms"]
        probe.first = tunnel_after_sweep
        return []

    monkeypatch.setattr("app.incident_close.close_open_incidents", close_open_incidents)
    return queue, runner, clock, probe, waits, closed


@pytest.mark.asyncio
async def test_a_passing_tunnel_recheck_leaves_open_incidents_to_the_sweep(tmp_path: Path, monkeypatch) -> None:
    """12-29 16:49 F82-R failed on open_incidents=4 and tunnel_ping_lost=2 together, so the sweep (open incidents
    only) never ran. The recheck decides the tunnel before the sweep's condition is read; with the tunnel recovered
    the incidents are swept, and the collect after the sweep is judged on its own tunnel reading: a pass injects."""
    queue, runner, clock, probe, waits, closed = _sweep_queue(
        tmp_path, monkeypatch, tunnel_after_sweep=_proc((0, 1.5))
    )
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "running", state.reason
    # first collect, recollect (recheck's tunnel reading), collect after the sweep (its own tunnel reading)
    assert closed == [True] and probe.calls == 3 and probe.reuse_calls == 1
    assert probe.recheck_calls == 1 and len(waits) == 1
    preflight = json.loads((runner.artifact_store.root / state.current_run_id / "preflight.json").read_text())
    checks = {check["name"]: check["value"] for check in preflight["checks"]}
    assert checks["open_incidents"] == 0 and checks["tunnel_ping_lost"] == 0 and checks["tunnel_ping_max_ms"] == 1.5
    record = preflight["tunnel_ping_recheck"]
    assert record["passed"] is True
    after = dict(record["after_sweep"])
    observations = after.pop("observations")
    assert after == {**_proc((0, 1.5)), "at": clock.value.strftime("%Y-%m-%dT%H:%M:%SZ"), "passed": True}
    assert observations["open_incidents"] == 0 and observations["tunnel_ping_lost"] == 0
    assert record["recollect"]["observations"]["open_incidents"] == 4  # the recollect met the sweep as before


@pytest.mark.asyncio
async def test_a_tunnel_failing_again_after_the_sweep_restarts_without_a_second_wait(
    tmp_path: Path, monkeypatch
) -> None:
    """Review-tunnel-c item 5: the collect after the sweep is newer than the late recheck. When its own tunnel reading
    fails again, an older pass must not cover it: the cycle restarts, with all three rounds in the reason, and the
    late wait is not repeated."""
    queue, runner, clock, probe, waits, closed = _sweep_queue(
        tmp_path, monkeypatch, tunnel_after_sweep=_proc((1, 6.0), (2, 5.0))
    )
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "cycle_reset" and runner.started == []
    # first collect, recollect (recheck's tunnel reading), collect after the sweep (its own tunnel reading)
    assert closed == [True] and probe.calls == 3 and probe.reuse_calls == 1
    assert probe.recheck_calls == 1 and len(waits) == 1
    assert "preflight not clean at buffer end (dirty): tunnel_ping_lost=2 (fail, lte 1)" in state.reason
    assert (
        "tunnel ping recheck: first lost 1 of 10 max_ms 40, then lost 2 of 20 max_ms 3 "
        "(tunnel_ping_lost=2 tunnel_ping_max_ms=3); after 90s "
        "recheck lost 0 of 10 max_ms 2, 20 not read (the 10 lost none) (tunnel_ping_lost=0 tunnel_ping_max_ms=2) "
        "(pass); collected again at 2026-07-16T10:10:00Z with the recheck's tunnel reading; "
        "after the sweep collect lost 1 of 10 max_ms 6, then lost 2 of 20 max_ms 5 "
        "(tunnel_ping_lost=2 tunnel_ping_max_ms=5) (fail)"
    ) in state.reason


@pytest.mark.asyncio
async def test_a_tunnel_failing_first_after_the_sweep_restarts_without_a_late_recheck(
    tmp_path: Path, monkeypatch
) -> None:
    """Review-tunnel-d: the first collect's tunnel passes and only open incidents fail, so the sweep runs; when the
    collect after the sweep is the first to fail tunnel_ping_lost, the cycle restarts at once with no late recheck
    (tb-master 2026-12-30: the collect after the sweep is judged on its new values, no further wait). As before."""
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "open_incidents": 4}, _proc((0, 1.8)), [_proc((0, 1.0))]
    )
    closed = []

    def close_open_incidents():
        closed.append(True)
        probe.obs.update(open_incidents=0, tunnel_ping_lost=2, tunnel_ping_max_ms=3.0)
        probe.first = _FIRST_LOST_2
        return []

    monkeypatch.setattr("app.incident_close.close_open_incidents", close_open_incidents)
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "cycle_reset" and runner.started == [] and closed == [True]
    assert waits == [] and probe.recheck_calls == 0 and probe.reuse_calls == 0 and probe.calls == 2
    assert "preflight not clean at buffer end (dirty): tunnel_ping_lost=2 (fail, lte 1)" in state.reason
    assert "tunnel ping recheck" not in state.reason


@pytest.mark.asyncio
async def test_a_recollect_after_a_passing_tunnel_recheck_restarts_on_a_new_failure(
    tmp_path: Path, monkeypatch
) -> None:
    """tb-master decision 2026-12-30: after a passing recheck every other row is collected again (R6 means clean right
    before t1, the first values are a wait old). A row that fails there for the first time (a new alarm) restarts the
    cycle: not swept (only open incidents are), no second wait, no new tunnel read, every collect in the record."""
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "tunnel_ping_lost": 2}, _FIRST_LOST_2, [_proc((0, 2.0))]
    )
    probe.before_recollect = lambda p: p.obs.update(active_alarms=1)
    closed = []
    monkeypatch.setattr("app.incident_close.close_open_incidents", lambda: closed.append(True) or [])
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "cycle_reset" and runner.started == [] and closed == []
    assert probe.calls == 2 and probe.reuse_calls == 1 and probe.recheck_calls == 1 and len(waits) == 1
    assert "preflight not clean at buffer end (dirty): active_alarms=1 (fail, eq 0)" in state.reason
    assert "tunnel_ping_lost=2 (fail" not in state.reason  # the tunnel rows passed on the recheck
    assert "recheck lost 0 of 10 max_ms 2, 20 not read (the 10 lost none)" in state.reason
    assert "collected again at " in state.reason


@pytest.mark.asyncio
async def test_the_collects_after_the_tunnel_recheck_wait_use_the_time_after_it(tmp_path: Path, monkeypatch) -> None:
    """The probe holds the loadgen summary to 30 s of ``now`` and the R6 window ends at it: the recollect and the
    collect after the sweep take the time after the wait, not the gate's first time (0cdca43b's sweep collect used
    the first one, 90 s stale)."""
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "open_incidents": 4, "tunnel_ping_lost": 2}, _FIRST_LOST_2, [_proc((0, 2.0))]
    )

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock.value += timedelta(seconds=seconds)

    queue._sleep = sleep  # type: ignore[method-assign]

    def close_open_incidents():
        probe.obs.update(open_incidents=0, tunnel_ping_lost=0)
        probe.first = _proc((0, 1.0))
        return []

    monkeypatch.setattr("app.incident_close.close_open_incidents", close_open_incidents)
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "running", state.reason
    first, recollect, after_sweep = probe.nows
    assert recollect - first == timedelta(seconds=90) and after_sweep == recollect
    preflight = json.loads((runner.artifact_store.root / state.current_run_id / "preflight.json").read_text())
    assert preflight["window"][1] == recollect.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.asyncio
async def test_the_start_window_is_checked_again_after_the_tunnel_recheck_wait(tmp_path: Path) -> None:
    """Review-tunnel-c: the wait may carry the injection past its start cap. After it the gate looks at the start
    window again and takes the same way out as at its start (pause with the start cap reason), before any start."""
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "tunnel_ping_lost": 2}, _FIRST_LOST_2, [_proc((0, 2.0))]
    )

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock.value += timedelta(seconds=seconds)

    queue._sleep = sleep  # type: ignore[method-assign]
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    clock.value = state_expected(state)
    state = await queue.tick()  # -> cycle_buffer
    clock.value = state_expected(state)
    cap = clock.value + timedelta(seconds=30)  # passes during the 90 s wait
    seen = []

    def gate(scenario_id, at, what, **_kw):
        seen.append(at)
        if at < cap:
            return "go", None, None
        return "pause", f"start cap: {scenario_id} {what} is after its cap", None

    queue._start_window_gate = gate  # type: ignore[method-assign]
    state = await queue.tick()
    assert state.phase == "paused" and runner.started == []
    assert "start cap: F01-R injection is after its cap" in state.reason
    assert len(waits) == 1 and len(seen) == 2 and seen[1] >= cap


@pytest.mark.asyncio
async def test_the_tunnel_recheck_wait_runs_off_the_event_loop(tmp_path: Path) -> None:
    """The wait and the late reads sit in the buffer gate's worker thread: the loop (API, watchdog, heartbeat) keeps
    turning while it sleeps (the same proof as test_cycle_buffer_preflight_gate_runs_off_the_event_loop)."""
    import time

    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "tunnel_ping_lost": 2}, _FIRST_LOST_2, [_proc((0, 2.0))]
    )
    queue._sleep = time.sleep  # type: ignore[method-assign]
    queue.tunnel_ping_recheck_delay_sec = 0.4
    await queue.start()
    state = await queue.tick()  # -> cycle_normal
    clock.value = state_expected(state)
    state = await queue.tick()  # -> cycle_buffer
    clock.value = state_expected(state)
    state, beats = await _count_beats_during(queue.tick())
    assert state.phase == "running" and probe.recheck_calls == 1
    assert beats >= 10, f"event loop was held during the tunnel recheck wait (beats={beats})"


@pytest.mark.asyncio
async def test_a_failing_tunnel_recheck_keeps_the_sweep_off(tmp_path: Path, monkeypatch) -> None:
    from tests.test_preflight import VM_CLEAN

    queue, runner, clock, probe, waits = _tunnel_queue(
        tmp_path, {**VM_CLEAN, "open_incidents": 4, "tunnel_ping_lost": 2}, _FIRST_LOST_2,
        [_proc((1, 2.0), (5, 2.0))],
    )
    closed = []
    monkeypatch.setattr("app.incident_close.close_open_incidents", lambda: closed.append(True) or [])
    state = await _tick_to_buffer_end(queue, clock)
    assert state.phase == "cycle_reset" and closed == [] and probe.calls == 1
    assert "open_incidents=4 (fail, eq 0)" in state.reason and "tunnel_ping_lost=2 (fail, lte 1)" in state.reason
    assert "recheck lost 1 of 10 max_ms 2, then lost 5 of 20 max_ms 2" in state.reason


@pytest.mark.asyncio
async def test_a_vm_decoy_holds_as_rolling_until_its_revert(tmp_path: Path) -> None:
    """T4U-2 (review rv-t4u R1 (a)): a VM decoy is «rolling» after its change and is polled until the revert at the
    end of its gap; the queue waits the gap plus the revert call before it gives up."""
    from app.decoys import DecoyRecord, VmDecoyExecutor

    queue, *_ = make_cycle_queue(tmp_path)
    calls = []
    vm = VmDecoyExecutor(process_runner=lambda argv, **k: calls.append(argv[3:]) or subprocess.CompletedProcess(argv, 0, "", ""))
    record = DecoyRecord(id="d1", window="normal", planned_at="2026-07-16T08:30:00Z", kind="war_redeploy",
                         namespace="civil-petition-vm", deployment="petition-was01", node="was01", gap_sec=600,
                         service_name="was01", target_id="uuid-was01", relation="same_domain", value="x")
    started = await queue._start_decoy(vm, record, datetime(2026, 7, 16, 8, 30, tzinfo=timezone.utc))
    assert started.status == "rolling" and calls == [["was01", "--decoy-change", "war_redeploy"]]
    from app.decoys import VM_DECOY_CALL_TIMEOUT_SEC

    assert queue._decoy_timeout(vm, started, SimpleNamespace(rollout_timeout_sec=420)) == 600 + 2 * VM_DECOY_CALL_TIMEOUT_SEC



@pytest.mark.asyncio
async def test_a_vm_decoy_left_changed_restarts_the_cycle_at_the_buffer(tmp_path: Path) -> None:
    """Review rv-t4u2 N4: a VM decoy whose revert failed is recorded unsettled; the buffer gate sees it."""
    from app.decoys import DecoyRecord, VmDecoyExecutor

    queue, *_ = make_cycle_queue(tmp_path)
    answers = [subprocess.CompletedProcess([], 124, "", "limit\n"), subprocess.CompletedProcess([], 1, "", "lock\n")]
    vm = VmDecoyExecutor(process_runner=lambda argv, **k: answers.pop(0))
    record = DecoyRecord(id="d1", window="normal", planned_at="2026-07-16T08:30:00Z", kind="war_redeploy",
                         namespace="civil-petition-vm", deployment="petition-was01", node="was01", gap_sec=600,
                         service_name="was01", target_id="uuid-was01", relation="same_domain", value="x")
    failed = await queue._start_decoy(vm, record, datetime(2026, 7, 16, 8, 30, tzinfo=timezone.utc))
    assert failed.status == "failed" and failed.unsettled is True
    queue._decoy_policy = lambda: (SimpleNamespace(), "sha")  # the gate only needs the policy to be loaded
    queue._decoy_executor_for = lambda policy: vm
    reason = await queue._unsettled_decoy(SimpleNamespace(cycle_decoys=[failed]))
    assert reason and "may still hold its change" in reason
    settled = failed.model_copy(update={"unsettled": None})
    assert await queue._unsettled_decoy(SimpleNamespace(cycle_decoys=[settled])) is None


def _vm_record(**update):
    from app.decoys import DecoyRecord

    record = DecoyRecord(id="d1", window="normal", planned_at="2026-07-16T08:30:00Z", kind="config_reapply",
                         namespace="civil-petition-vm", deployment="petition-web01", node="web01", gap_sec=600,
                         service_name="web01", target_id="uuid-web01", relation="same_domain", value="x")
    return record.model_copy(update=update)


@pytest.mark.asyncio
async def test_a_busy_vm_decoy_change_is_skipped_without_a_revert(tmp_path: Path) -> None:
    """Review rv-t4u3 L1: 75 comes before anything changed, so no revert follows and the cycle is not restarted."""
    from app.decoys import VmDecoyExecutor

    queue, *_ = make_cycle_queue(tmp_path)
    calls = []
    vm = VmDecoyExecutor(process_runner=lambda argv, **k: calls.append(argv[3:])
                         or subprocess.CompletedProcess(argv, 75, "", "operator lock on web01 is held\n"))
    record = await queue._start_decoy(vm, _vm_record(), datetime(2026, 7, 16, 8, 30, tzinfo=timezone.utc))
    assert record.status == "skipped" and record.unsettled is None and "busy (exit 75)" in record.detail
    assert calls == [["web01", "--decoy-change", "config_reapply"]]
    queue._decoy_policy = lambda: (SimpleNamespace(), "sha")
    queue._decoy_executor_for = lambda policy: vm
    assert await queue._unsettled_decoy(SimpleNamespace(cycle_decoys=[record])) is None


@pytest.mark.asyncio
async def test_a_vm_decoy_whose_timed_out_undo_fails_is_unsettled(tmp_path: Path) -> None:
    """Review rv-t4u3 L2: the queue gives up on a VM decoy (gap plus the revert call) and its undo fails: the record
    is unsettled and the buffer gate restarts the cycle with why. A Kubernetes decoy in the same spot is not."""
    queue, *_ = make_cycle_queue(tmp_path)

    class Failing:
        def rollout_done(self, record):
            raise RuntimeError("operator decoy --decoy-revert on web01 failed (exit 1): no route")

        def undo(self, record):
            raise RuntimeError("operator decoy --decoy-revert on web01 failed (exit 1): no route")

    rolling = _vm_record(status="rolling", started_at="2026-07-16T08:30:00Z")
    now = datetime(2026, 7, 16, 9, 30, tzinfo=timezone.utc)
    failed = await queue._poll_decoy(Failing(), rolling, now, 1200)
    assert failed.status == "failed" and failed.unsettled is True and "undo failed" in failed.detail
    queue._decoy_policy = lambda: (SimpleNamespace(), "sha")
    queue._decoy_executor_for = lambda policy: Failing()
    reason = await queue._unsettled_decoy(SimpleNamespace(cycle_decoys=[failed]))
    assert reason and "d1 on web01 may still hold its change" in reason
    kubernetes = rolling.model_copy(update={"node": None, "kind": "rollout_restart"})
    assert (await queue._poll_decoy(Failing(), kubernetes, now, 1200)).unsettled is None


@pytest.mark.asyncio
async def test_a_held_vm_decoy_stays_changed_through_the_recording_and_is_reverted_after_it(tmp_path: Path) -> None:
    """Command-session decision D1 (b): a VM decoy drawn «after_recording» is changed with a guard that outlasts the
    recording, is not polled or reverted at the buffer, is no unsettled residue, goes into the run's decoys.json as
    held, and is reverted when the cooldown ends (before the capture is waited for)."""
    from app.decoys import VmDecoyExecutor

    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    calls = []
    out = "@@ decoy-changed /etc/apache2/sites-available/petition.conf\n"
    vm = VmDecoyExecutor(process_runner=lambda argv, **k: calls.append(argv[3:])
                         or subprocess.CompletedProcess(argv, 0, out if "--decoy-change" in argv else "", ""))
    planned = _vm_record(revert="after_recording", gap_sec=None, guard_sec=9000)
    held = await queue._start_decoy(vm, planned, datetime(2026, 7, 16, 8, 30, tzinfo=timezone.utc))
    assert calls == [["web01", "--decoy-change", "config_reapply", "--guard-sec", "9000"]]
    assert held.status == "held" and held.finished_at and held.changed_paths == [
        "/etc/apache2/sites-available/petition.conf"]
    queue._decoy_policy = lambda: (SimpleNamespace(rollout_timeout_sec=420), "sha")
    queue._decoy_executor_for = lambda policy: vm
    assert await queue._unsettled_decoy(SimpleNamespace(cycle_decoys=[held])) is None
    assert vm.rollout_done(held) is False and len(calls) == 1  # never reverted on the gap's clock

    del queue._decoy_policy, queue._decoy_executor_for  # the real plan for the cycle itself
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    queue._decoy_policy = lambda **k: (SimpleNamespace(rollout_timeout_sec=420), "sha")
    queue._decoy_executor_for = lambda policy: vm
    state = state.model_copy(update={"cycle_decoys": [held], "cycle_decoy_seed": 7})
    queue._write(state)
    settled = await queue._settle_decoys_at_buffer(state)
    assert settled.cycle_decoys == [held] and len(calls) == 1
    queue._write_cycle_decoys(state.current_run_id, state)
    document = json.loads((runner.artifact_store.root / state.current_run_id / "decoys.json").read_text())
    assert [(r["status"], r["revert"], r["changed_paths"]) for r in document["decoys"]] == [
        ("held", "after_recording", ["/etc/apache2/sites-available/petition.conf"])]

    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id, t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()
    assert state.phase == "cycle_cooldown" and len(calls) == 1  # still held through the cooldown
    clock.value = state_expected(state) - timedelta(seconds=1)
    state = await queue.tick()
    assert state.phase == "cycle_cooldown" and len(calls) == 1
    # The recording window ends at the cooldown's end; the revert waits a minute past it (review rv-t4u4 L-C).
    clock.value = state_expected(state) + timedelta(seconds=59)
    state = await queue.tick()
    assert state.phase == "cycle_cooldown" and len(calls) == 1
    clock.value = state_expected(state) + timedelta(seconds=60)
    state = await queue.tick()
    assert state.phase == "waiting_capture"
    assert calls[-1] == ["web01", "--decoy-revert", "config_reapply"]
    assert [(r.status, r.detail) for r in state.cycle_decoys] == [("applied", "reverted after the recording")]
    assert state.phase_started_at == "2026-07-16T10:46:00Z"  # t2 + 30 min + 1 min


@pytest.mark.asyncio
async def test_a_held_vm_decoy_that_cannot_be_reverted_after_the_recording_pauses(tmp_path: Path) -> None:
    from app.decoys import VmDecoyExecutor

    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    vm = VmDecoyExecutor(process_runner=lambda argv, **k: subprocess.CompletedProcess(argv, 4, "", "executor down\n"))
    held = _vm_record(revert="after_recording", gap_sec=None, guard_sec=9000, status="held",
                      started_at="2026-07-16T08:30:00Z", finished_at="2026-07-16T08:31:00Z")
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    queue._decoy_policy = lambda **k: (SimpleNamespace(rollout_timeout_sec=420), "sha")
    queue._decoy_executor_for = lambda policy: vm
    queue._write(state.model_copy(update={"cycle_decoys": [held], "cycle_decoy_seed": 7}))
    _complete_injection(runner, scheduler, clock, state.current_run_id,
                        t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()
    clock.value = state_expected(state) + timedelta(seconds=60)
    state = await queue.tick()
    assert state.phase == "paused" and "decoy revert failed" in state.reason and "d1 on web01" in state.reason
    record = queue.snapshot().cycle_decoys[0]
    assert record.status == "failed" and record.unsettled is True


@pytest.mark.asyncio
async def test_a_restarted_cycle_reverts_its_held_vm_decoys_first(tmp_path: Path) -> None:
    from app.decoys import VmDecoyExecutor

    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    calls = []
    vm = VmDecoyExecutor(process_runner=lambda argv, **k: calls.append(argv[3:]) or subprocess.CompletedProcess(argv, 0, "", ""))
    queue._decoy_policy = lambda: (SimpleNamespace(rollout_timeout_sec=420), "sha")
    queue._decoy_executor_for = lambda policy: vm
    held = _vm_record(revert="after_recording", gap_sec=None, guard_sec=9000, status="held",
                      started_at="2026-07-16T08:30:00Z", finished_at="2026-07-16T08:31:00Z")
    await queue.start()
    state = await queue.tick()
    state = state.model_copy(update={"cycle_decoys": [held], "cycle_decoy_seed": 7})
    queue._write(state)
    state = queue._restart_cycle(state, "dirty gate")
    assert calls == [["web01", "--decoy-revert", "config_reapply"]]
    assert state.phase == "cycle_reset" and state.cycle_decoys == []


@pytest.mark.asyncio
async def test_the_buffer_gate_accepts_a_held_vm_decoy_and_writes_it_into_the_preflight_meta(tmp_path: Path) -> None:
    """Command-session decision D1 (b): at the buffer gate a VM decoy held through the recording is «a harmless
    decoy left changed». The drift gate and the probe get exactly what it left (its node, its files, its guard),
    and the preflight meta lists it. With no held decoy both are asked the old way and the meta keeps its shape."""
    from tests.test_preflight import VM_CLEAN

    queue, runner, _, _, clock = _vm_cycle_queue(tmp_path)

    class HeldProbe(_ObsProbe):
        held_seen: list = []

        def set_held_decoys(self, held):
            self.held_seen.append(held)

    vm_probe = HeldProbe(VM_CLEAN)
    queue.domain_preflight_probes = {"civil-petition": vm_probe}
    asked = []

    def state_gate(**kwargs):
        asked.append(kwargs)
        return None

    queue.vm_domain_state = state_gate
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer"
    site = "/etc/apache2/sites-available/petition.conf"
    held = _vm_record(revert="after_recording", gap_sec=None, guard_sec=16000, status="held", changed_paths=[site],
                      started_at="2026-07-16T08:30:00Z", finished_at="2026-07-16T08:31:00Z")
    queue._write(state.model_copy(update={"cycle_decoys": [held], "cycle_decoy_seed": 7}))
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "running", state.reason
    expected = {"web01": {"paths": {site}, "guards": 1, "ids": ["d1"]}}
    assert asked == [{"excused": expected}]
    assert vm_probe.held_seen == [expected, {}]  # set for the collect, cleared after it
    verdict = json.loads((runner.artifact_store.root / state.current_run_id / "preflight.json").read_text())
    assert verdict["held_decoys"] == [{"id": "d1", "node": "web01", "kind": "config_reapply", "changed_paths": [site],
                                       "started_at": "2026-07-16T08:30:00Z", "revert": "after_recording"}]
    decoys = json.loads((runner.artifact_store.root / state.current_run_id / "decoys.json").read_text())
    assert [(r["status"], r["revert"]) for r in decoys["decoys"]] == [("held", "after_recording")]


@pytest.mark.asyncio
async def test_without_a_held_decoy_the_gate_and_its_meta_keep_their_shape(tmp_path: Path) -> None:
    from tests.test_preflight import VM_CLEAN

    queue, runner, _, _, clock = _vm_cycle_queue(tmp_path)
    queue.domain_preflight_probes = {"civil-petition": _ObsProbe(VM_CLEAN)}
    asked = []
    queue.vm_domain_state = lambda: asked.append(1)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    assert asked == [1]
    verdict = json.loads((runner.artifact_store.root / state.current_run_id / "preflight.json").read_text())
    assert "held_decoys" not in verdict


def _held_at(**update):
    return _vm_record(kind="war_redeploy", node="was01", deployment="petition-was01", service_name="was01",
                      target_id="uuid-was01", revert="after_recording", gap_sec=None, guard_sec=16000, status="held",
                      started_at="2026-07-16T08:30:00Z", finished_at="2026-07-16T08:31:00Z").model_copy(update=update)


async def _paused_with(queue, runner, clock, records):
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    state = state.model_copy(update={"cycle_decoys": records, "cycle_decoy_seed": 7})
    queue._write(state)
    return queue._pause(state, "operator stop")


def _vm_executor(answers):
    from app.decoys import VmDecoyExecutor

    calls = []

    def run(argv, **k):
        calls.append(argv[3:])
        code = answers.pop(0) if answers else 0
        return subprocess.CompletedProcess(argv, code, "", "" if code == 0 else "no route to was01\n")

    return VmDecoyExecutor(process_runner=run), calls


@pytest.mark.asyncio
async def test_a_resumed_cycle_puts_back_its_held_and_rolling_vm_decoys_before_the_new_plan(tmp_path: Path) -> None:
    """Review rv-t4u4 M1 (its reproduction): paused in running with a held decoy and a rolling VM decoy, resumed,
    the first reset tick reverts both before the new plan replaces the records. A revert that fails pauses again and
    keeps the record; the next resume tries again."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    rolling = _vm_record(id="d2", status="rolling", gap_sec=600, started_at="2026-07-16T09:00:00Z")
    await _paused_with(queue, runner, clock, [_held_at(), rolling])
    vm, calls = _vm_executor([1])
    queue._decoy_policy = lambda **k: (SimpleNamespace(rollout_timeout_sec=420), "sha")
    queue._decoy_executor_for = lambda policy: vm
    queue._plan_cycle_decoys = lambda state, scenario_id, now: (None, None, [])
    await queue.resume()
    state = await queue.tick()
    assert calls == [["was01", "--decoy-revert", "war_redeploy"], ["web01", "--decoy-revert", "config_reapply"]]
    assert state.phase == "paused" and "d1 on was01" in state.reason and "decoy revert failed" in state.reason
    assert [(r.id, r.status, r.unsettled) for r in state.cycle_decoys] == [("d1", "failed", True),
                                                                          ("d2", "rolled_back", None)]
    assert state.cycle_decoys[1].detail == "reverted before the next cycle"

    await queue.resume()
    state = await queue.tick()
    assert calls[-1] == ["was01", "--decoy-revert", "war_redeploy"] and len(calls) == 3
    assert state.phase != "paused", state.reason
    for _ in range(5):
        if state.phase == "cycle_normal":
            break
        clock.value = max(clock.value, state_expected(state))
        state = await queue.tick()
    assert state.phase == "cycle_normal" and state.cycle_decoys == [] and len(calls) == 3


@pytest.mark.asyncio
async def test_a_cancel_puts_back_held_vm_decoys_and_refuses_when_it_cannot(tmp_path: Path) -> None:
    """Review rv-t4u4 M1: cancel puts a held decoy back before it completes the queue. When the revert fails the
    queue stays paused with the record (unsettled), so no new queue starts on top of the change."""
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    await _paused_with(queue, runner, clock, [_held_at()])
    vm, calls = _vm_executor([4])
    queue._decoy_policy = lambda **k: (SimpleNamespace(rollout_timeout_sec=420), "sha")
    queue._decoy_executor_for = lambda policy: vm
    with pytest.raises(RuntimeError, match="cancel refused: decoy revert failed"):
        await queue.cancel("done")
    state = queue.snapshot()
    assert state.phase == "paused" and state.cycle_decoys[0].unsettled is True and "d1 on was01" in state.reason
    state = await queue.cancel("done")
    assert state.phase == "completed" and len(calls) == 2
    assert all(call == ["was01", "--decoy-revert", "war_redeploy"] for call in calls)


@pytest.mark.asyncio
async def test_a_held_guard_that_would_end_inside_the_recording_restarts_the_cycle(tmp_path: Path) -> None:
    """Review rv-t4u4 L-A: the runner stood still before the recording, so a held decoy's guard (an absolute
    deadline) would revert as root inside this recording. At the buffer end the cycle restarts instead, and the
    restart puts the decoy back first. A guard that outlasts injection, cooldown, the revert's minute and 600 s
    passes."""
    from tests.test_preflight import VM_CLEAN

    queue, runner, _, _, clock = _vm_cycle_queue(tmp_path)
    queue.domain_preflight_probes = {"civil-petition": _ObsProbe(VM_CLEAN)}
    queue.vm_domain_state = lambda **k: None
    vm, calls = _vm_executor([])
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer"
    buffer_end = state_expected(state)
    # manifest_root is unset here: the longest the guard was sized for (3600 s) counts.
    need = buffer_end + timedelta(seconds=3600 + 1800 + 60 + 600)
    started = datetime(2026, 7, 16, 8, 30, tzinfo=timezone.utc)
    short = _held_at(guard_sec=int((need - started).total_seconds()) - 1)
    queue._write(state.model_copy(update={"cycle_decoys": [short], "cycle_decoy_seed": 7}))
    queue._decoy_policy = lambda **k: (SimpleNamespace(rollout_timeout_sec=420), "sha")
    queue._decoy_executor_for = lambda policy: vm
    clock.value = buffer_end
    state = await queue.tick()
    assert state.phase == "cycle_reset" and runner.started == []
    assert "d1 on was01: its guard ends" in state.reason and calls == [["was01", "--decoy-revert", "war_redeploy"]]

    enough = short.model_copy(update={"guard_sec": short.guard_sec + 1})
    assert queue._held_guard_blocker(SimpleNamespace(cycle_decoys=[enough]), "F01-R") is None
    assert queue._held_guard_blocker(SimpleNamespace(cycle_decoys=[short]), "F01-R") is not None
    # Only held decoys have a guard that outlasts the fault; others are not asked.
    assert queue._held_guard_blocker(
        SimpleNamespace(cycle_decoys=[short.model_copy(update={"status": "applied"})]), "F01-R") is None


def test_the_held_guard_reads_the_scenarios_longest_injection(tmp_path: Path) -> None:
    queue, *_ = make_cycle_queue(tmp_path)
    root = tmp_path / "manifests"
    root.mkdir()
    (root / "a.yaml").write_text(json.dumps(
        {"id": "F01-R", "execution": {"controller": {"runtime": {"max_injection_duration": "25m"}}}}))
    (root / "b.yaml").write_text(json.dumps({"id": "F02-R", "execution": {"controller": {"runtime": {}}}}))
    (root / "c.yaml").write_text("not json")
    queue.manifest_root = root
    assert queue._scenario_max_injection_sec("F01-R") == 1500
    assert queue._scenario_max_injection_sec("F02-R") == 1200  # the controller's default
    assert queue._scenario_max_injection_sec("F99-X") == 3600  # unknown: the longest the guard was sized for


def test_the_held_guard_reads_the_approved_manifests_where_the_controller_does(tmp_path: Path) -> None:
    """Review rv-t4u5 N1: the injection length is read from the approved manifests as they are, at the place
    manifests.py hands to parse_controller (execution.controller.runtime). Reading another place gives the
    controller's default 1200 for every one of them."""
    from app.controller import parse_controller

    root = Path(__file__).resolve().parents[2].parent / "testbed-services/scripts/scenarios/manifests"
    if not (root / "f08-h-rollout-plus-external-fault.yaml").is_file():
        pytest.skip("testbed-services manifests are not checked out next to the runner")
    queue, *_ = make_cycle_queue(tmp_path)
    queue.manifest_root = root
    assert queue._scenario_max_injection_sec("F08-H") == 900  # its runtime says 15m
    seen = set()
    for path in sorted(root.glob("*.yaml")):
        document = json.loads(path.read_text())
        controller = document["execution"]["controller"]
        if controller.get("live_enabled") is not True:
            continue
        expected = parse_controller(controller["runtime"]).max_injection_duration_sec
        assert queue._scenario_max_injection_sec(document["id"]) == expected, document["id"]
        seen.add(expected)
    assert len(seen) > 1, seen


@pytest.mark.asyncio
async def test_the_cycle_buffer_gate_holds_on_a_loaded_119_and_the_window_peak_goes_into_preflight(tmp_path: Path) -> None:
    """Q44 answer, task 1: the buffer gate holds while 119 is over its limits (the buffer stays, no restart, no
    pause); once it starts, cooldown entry adds 119's highest CPU and load from the cycle start to the injection end
    to preflight.json before the capture reads it."""
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)
    answers = [{"cpu_busy_pct": 50.0, "steal_pct": 12.0, "load1_min": 5.0, "window_sec": 600.0}]
    queue.monitoring_load_probe = lambda: answers[0]
    from tests.test_live_queue import FakePreflightProbe

    queue.preflight_probe = FakePreflightProbe(FakePreflightProbe.CLEAN)
    peaks = []
    queue.monitoring_load_peak = lambda start, end: peaks.append((start, end)) or {
        "from": "x", "to": "y", "cpu_busy_pct_max": 88.8, "steal_pct_max": 12.4, "load1_max": 23.4}
    await queue.start()
    state = await queue.tick()
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer"
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer" and runner.started == []
    answers[0] = {"cpu_busy_pct": 50.0, "steal_pct": 1.0, "load1_min": 5.0, "window_sec": 600.0}
    clock.value += timedelta(seconds=30)
    state = await queue.tick()
    assert state.phase == "running" and runner.started == [("F01-R", "run")], state.reason
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id, t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()
    assert state.phase == "cycle_cooldown"
    recorded = json.loads((runner.artifact_store.root / run_id / "preflight.json").read_text())
    assert recorded["monitoring_load_window"]["load1_max"] == 23.4
    assert recorded["monitoring_load_window"]["steal_pct_max"] == 12.4
    assert recorded["monitoring_load_gate"]["cpu_busy_pct"] == 50.0
    start, end = peaks[0]
    assert start == datetime.strptime(state.cycle_started_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert end == datetime(2026, 7, 16, 10, 15, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_a_failed_119_peak_read_is_recorded_and_does_not_stop_the_cycle(tmp_path: Path) -> None:
    queue, runner, _, scheduler, clock = make_cycle_queue(tmp_path)

    def broken(start, end):
        raise RuntimeError("119 unreachable")

    queue.monitoring_load_peak = broken
    from tests.test_live_queue import FakePreflightProbe

    queue.preflight_probe = FakePreflightProbe(FakePreflightProbe.CLEAN)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    run_id = state.current_run_id
    _complete_injection(runner, scheduler, clock, run_id, t1="2026-07-16T10:10:00Z", t2="2026-07-16T10:15:00Z")
    state = await queue.tick()
    assert state.phase == "cycle_cooldown"
    recorded = json.loads((runner.artifact_store.root / run_id / "preflight.json").read_text())
    assert recorded["monitoring_load_window"] == {"error": "RuntimeError: 119 unreachable"}


# --- start-time cap (2026-12-10, controllers.json start_not_after_kst) ---------

KST_0400 = datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)  # 2026-12-10 04:00 KST


def _cap_registry(tmp_path: Path, caps: dict) -> Path:
    """caps: scenario id -> cap "HH:MM", None (no bound) or a dict of controller window keys."""
    path = tmp_path / "controllers-start-cap.json"
    controllers = {
        sid: (cap if isinstance(cap, dict) else {"start_not_after_kst": cap} if cap is not None else {})
        for sid, cap in caps.items()
    }
    path.write_text(json.dumps({"controllers": controllers}), encoding="utf-8")
    return path


async def _capped_queue(tmp_path: Path, caps: dict, at: datetime):
    queue, runner, coordinator, scheduler, clock = make_cycle_queue(tmp_path)
    clock.value = at
    await queue.start()
    # Set after start: start freezes the approved list, which reads the registry only together with a manifest root.
    queue.scenario_registry_path = _cap_registry(tmp_path, caps)
    restores: list[str] = []
    original = queue._restore_golden

    def restore(scenario_id):
        restores.append(scenario_id)
        return original(scenario_id)

    queue._restore_golden = restore  # type: ignore[method-assign]
    return queue, runner, clock, restores


def test_start_cap_reads_the_kst_day_whatever_the_clock_zone() -> None:
    from app.live_queue import start_cap_passed

    utc = timezone.utc
    assert not start_cap_passed("07:00", datetime(2026, 12, 9, 21, 59, tzinfo=utc))  # 06:59 KST
    assert not start_cap_passed("07:00", datetime(2026, 12, 9, 22, 0, tzinfo=utc))  # 07:00:00 KST
    assert start_cap_passed("07:00", datetime(2026, 12, 9, 22, 0, 1, tzinfo=utc))  # 07:00:01 KST
    assert start_cap_passed("07:00", datetime(2026, 12, 10, 14, 59, tzinfo=utc))  # 23:59 KST, same KST date
    assert not start_cap_passed("07:00", datetime(2026, 12, 10, 15, 30, tzinfo=utc))  # 00:30 KST, next KST day
    kst = timezone(timedelta(hours=9))
    assert start_cap_passed("07:00", datetime(2026, 12, 10, 7, 30, tzinfo=kst))
    assert not start_cap_passed("07:00", datetime(2026, 12, 9, 21, 0))  # naive = UTC = 06:00 KST
    for bad in ("7:00", "24:00", "07:60", 700, None):
        assert start_cap_passed(bad, datetime(2026, 12, 9, 18, 0, tzinfo=utc))  # unreadable: fail closed


@pytest.mark.asyncio
async def test_start_cap_pauses_before_a_cycle_whose_earliest_injection_is_past_it(tmp_path: Path) -> None:
    """05:00 KST + normal 2h + buffer 10m = 07:10 KST, past a 07:00 cap: no restore, no lead-in, a pause that says why."""
    queue, runner, clock, restores = await _capped_queue(
        tmp_path, {"F01-R": "07:00"}, KST_0400 + timedelta(hours=1)
    )

    state = await queue.tick()

    assert state.phase == "paused"
    assert state.paused_from_phase == "cycle_reset"
    assert state.reason.startswith("start cap: F01-R earliest injection 2026-12-10 07:10 KST is after")
    assert "start_not_after_kst '07:00'" in state.reason
    assert restores == [] and runner.started == []


@pytest.mark.asyncio
async def test_start_cap_lets_a_cycle_that_fits_inject(tmp_path: Path) -> None:
    queue, runner, clock, restores = await _capped_queue(tmp_path, {"F01-R": "07:00"}, KST_0400)

    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R", start=False)

    assert state.phase == "running"
    assert restores == ["F01-R"]
    assert clock.value == KST_0400 + timedelta(hours=2, minutes=10)  # 06:10 KST


@pytest.mark.asyncio
async def test_start_cap_pauses_at_buffer_end_when_the_injection_slipped_past_it(tmp_path: Path) -> None:
    """The reset fitted (earliest 06:10 KST), but the buffer ended late (a held gate, a slow restore): at 06:20 KST a
    06:15 cap stops the injection before runner.start, without a cycle restart."""
    queue, runner, clock, _ = await _capped_queue(tmp_path, {"F01-R": "06:15"}, KST_0400)
    state = await queue.tick()
    assert state.phase == "cycle_normal"
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer"
    clock.value = KST_0400 + timedelta(hours=2, minutes=20)  # 06:20 KST

    state = await queue.tick()

    assert state.phase == "paused"
    assert state.paused_from_phase == "cycle_buffer"
    assert state.reason.startswith("start cap: F01-R injection 2026-12-10 06:20 KST is after")
    assert runner.started == []
    assert state.cycle_restart_counts == {}


@pytest.mark.asyncio
async def test_an_executor_start_cap_refusal_pauses_instead_of_restarting_the_cycle(tmp_path: Path) -> None:
    """The executor refused past the cap (testbed-services executor_common): a restart would only start later."""
    detail = (
        "profile_apply_failed:CalledProcessError:profile control refused: profile preflight failed: "
        "refused: start_not_after_kst 07:00: it is 2026-12-10 07:00:20 KST, after the start cap of the day; "
        "the injection must not start now"
    )
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    queue._controller_retry_reason = lambda run_id: detail  # type: ignore[method-assign]
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": False})

    state = await queue.tick()

    assert state.phase == "paused"
    assert state.reason.startswith("start cap: executor refused the injection: scenario evidence failed")
    assert detail in state.reason
    assert state.cycle_restart_counts == {}


@pytest.mark.asyncio
async def test_start_cap_leaves_uncapped_and_unlisted_scenarios_alone(tmp_path: Path) -> None:
    """No key, or no registry entry: the 17:00 KST cycle runs as before."""
    for caps, sub in (({"F01-R": None}, "no-key"), ({"F01-H": "07:00"}, "unlisted")):
        (tmp_path / sub).mkdir()
        queue, runner, clock, restores = await _capped_queue(tmp_path / sub, caps, NOW)
        state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R", start=False)
        assert state.phase == "running", sub
        assert restores == ["F01-R"], sub


def test_an_unreadable_registry_gives_no_early_stop(tmp_path: Path) -> None:
    queue, _, _, _, _ = make_cycle_queue(tmp_path)
    queue.scenario_registry_path = tmp_path / "missing.json"
    assert queue._start_cap("F01-R") is None
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    queue.scenario_registry_path = tmp_path / "broken.json"
    assert queue._start_cap("F01-R") is None


# --- start-time floor (2026-12-10, controllers.json start_not_before_kst) --------

WINDOW = {"start_not_before_kst": "05:10", "start_not_after_kst": "07:00"}
KST_0230 = datetime(2026, 12, 9, 17, 30, tzinfo=timezone.utc)  # 2026-12-10 02:30 KST


def test_start_window_position_reads_both_bounds_on_the_kst_day() -> None:
    from app.live_queue import start_window_position

    utc = timezone.utc
    assert start_window_position("05:10", "07:00", datetime(2026, 12, 9, 20, 9, 59, tzinfo=utc)) == (
        "before_floor", datetime(2026, 12, 10, 5, 10, tzinfo=timezone(timedelta(hours=9))))
    assert start_window_position("05:10", "07:00", datetime(2026, 12, 9, 20, 10, tzinfo=utc))[0] == "inside"
    assert start_window_position("05:10", "07:00", datetime(2026, 12, 9, 22, 0, tzinfo=utc))[0] == "inside"
    assert start_window_position("05:10", "07:00", datetime(2026, 12, 9, 22, 0, 1, tzinfo=utc))[0] == "after_cap"
    assert start_window_position("05:10", None, datetime(2026, 12, 10, 14, 59, tzinfo=utc))[0] == "inside"
    assert start_window_position(None, None, datetime(2026, 12, 10, 3, 0, tzinfo=utc))[0] == "inside"
    # Across midnight: 22:00 to 02:00 KST.
    kst = timezone(timedelta(hours=9))
    assert start_window_position("22:00", "02:00", datetime(2026, 12, 10, 23, 30, tzinfo=kst))[0] == "inside"
    assert start_window_position("22:00", "02:00", datetime(2026, 12, 11, 1, 30, tzinfo=kst))[0] == "inside"
    assert start_window_position("22:00", "02:00", datetime(2026, 12, 11, 12, 0, tzinfo=kst)) == (
        "before_floor", datetime(2026, 12, 11, 22, 0, tzinfo=kst))
    assert start_window_position("5:10", "07:00", datetime(2026, 12, 10, 3, 0, tzinfo=utc))[0] == "unreadable"


@pytest.mark.asyncio
async def test_start_floor_holds_a_cycle_started_a_little_early_then_injects_inside(tmp_path: Path) -> None:
    """02:30 KST + 2h10m = 04:40, 30 minutes before a 05:10 floor: the cycle start waits in cycle_reset (no restore),
    then runs and injects at the floor."""
    queue, runner, clock, restores = await _capped_queue(tmp_path, {"F01-R": WINDOW}, KST_0230)

    state = await queue.tick()

    assert state.phase == "cycle_reset"
    assert state.reason == (
        "start floor: F01-R earliest injection 2026-12-10 04:40 KST is before its start_not_before_kst '05:10'; "
        "holding the cycle start 30 min"
    )
    assert state.expected_transition_at == "2026-12-09T18:00:01Z"
    assert restores == [] and runner.started == []
    assert (await queue.tick()).phase == "cycle_reset"  # still held

    clock.value = state_expected(state)
    state = await _advance_to_injection(queue, runner, clock, scenario_id="F01-R", start=False)

    assert restores == ["F01-R"]
    assert clock.value >= datetime(2026, 12, 9, 20, 10, tzinfo=timezone.utc)  # at or after 05:10 KST


@pytest.mark.asyncio
async def test_start_floor_far_off_pauses_instead_of_holding_the_queue(tmp_path: Path) -> None:
    queue, runner, clock, restores = await _capped_queue(
        tmp_path, {"F01-R": WINDOW}, KST_0230 - timedelta(hours=1, minutes=30)
    )  # 01:00 KST: earliest 03:10, two hours before the floor

    state = await queue.tick()

    assert state.phase == "paused"
    assert state.reason == (
        "start cap: F01-R earliest injection 2026-12-10 03:10 KST is before its start_not_before_kst '05:10' by more "
        "than 60 min; not starting it (start it nearer its window, or cancel)"
    )
    assert restores == [] and runner.started == []


@pytest.mark.asyncio
async def test_start_floor_at_buffer_end_pauses_rather_than_injecting(tmp_path: Path) -> None:
    """The buffer gate never holds: an injection that would start before the floor there pauses. (The registry got a
    later floor while the cycle ran, as a deploy in the normal window would do.)"""
    queue, runner, clock, _ = await _capped_queue(tmp_path, {"F01-R": WINDOW}, KST_0400)
    state = await queue.tick()
    assert state.phase == "cycle_normal"
    clock.value = state_expected(state)
    state = await queue.tick()
    assert state.phase == "cycle_buffer"
    queue.scenario_registry_path = _cap_registry(
        tmp_path, {"F01-R": {"start_not_before_kst": "06:30", "start_not_after_kst": "07:00"}}
    )
    clock.value = state_expected(state)  # 06:10 KST

    state = await queue.tick()

    assert state.phase == "paused"
    assert state.reason == (
        "start cap: F01-R injection 2026-12-10 06:10 KST is before its start_not_before_kst '06:30'; "
        "not starting it (start it nearer its window, or cancel)"
    )
    assert runner.started == []


@pytest.mark.asyncio
async def test_an_executor_floor_refusal_also_pauses(tmp_path: Path) -> None:
    detail = (
        "profile_apply_failed:CalledProcessError:profile control refused: profile preflight failed: "
        "refused: start_not_before_kst 05:10: it is 2026-12-10 05:09:40 KST, before the start floor of the day; "
        "the injection must not start now"
    )
    queue, runner, _, _, clock = make_cycle_queue(tmp_path)
    queue._controller_retry_reason = lambda run_id: detail  # type: ignore[method-assign]
    await _advance_to_injection(queue, runner, clock, scenario_id="F01-R")
    runner.current = runner.current.model_copy(update={"status": "failed", "dirty": False})

    state = await queue.tick()

    assert state.phase == "paused"
    assert state.reason.startswith("start cap: executor refused the injection: ")
    assert state.cycle_restart_counts == {}


@pytest.mark.asyncio
async def test_resuming_a_start_cap_pause_pauses_again_without_a_restore(tmp_path: Path) -> None:
    """Review item 6 (c): resume re-enters cycle_reset, which reads the window again before any restore."""
    queue, runner, clock, restores = await _capped_queue(
        tmp_path, {"F01-R": "07:00"}, KST_0400 + timedelta(hours=1)
    )
    state = await queue.tick()
    assert state.phase == "paused" and state.reason.startswith("start cap: ")

    # resume checks readiness, which reads the registry only together with a manifest root (see _capped_queue).
    registry, queue.scenario_registry_path = queue.scenario_registry_path, None
    state = await queue.resume()
    queue.scenario_registry_path = registry
    assert state.phase == "cycle_reset"
    state = await queue.tick()

    assert state.phase == "paused"
    assert state.reason.startswith("start cap: F01-R earliest injection 2026-12-10 07:10 KST is after")
    assert restores == [] and runner.started == []


@pytest.mark.asyncio
async def test_an_unreadable_start_window_pauses_before_the_cycle(tmp_path: Path) -> None:
    queue, runner, clock, restores = await _capped_queue(
        tmp_path, {"F01-R": {"start_not_before_kst": "5:10", "start_not_after_kst": "07:00"}}, KST_0400
    )

    state = await queue.tick()

    assert state.phase == "paused"
    assert state.reason == (
        "start cap: F01-R earliest injection 2026-12-10 06:10 KST: its start window (start_not_before_kst '5:10', "
        "start_not_after_kst '07:00') is unreadable; not starting it (fix controllers.json)"
    )
    assert restores == []


@pytest.mark.asyncio
async def test_start_floor_holds_exactly_the_max_wait_and_pauses_one_second_beyond(tmp_path: Path) -> None:
    """START_FLOOR_MAX_WAIT (60 min) is inclusive: earliest injection 04:10 KST waits for a 05:10 floor, 04:09:59
    pauses."""
    held, _, _, restores = await _capped_queue(
        tmp_path, {"F01-R": WINDOW}, datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)
    )  # 02:00 KST
    state = await held.tick()
    assert state.phase == "cycle_reset"
    assert state.reason.endswith("holding the cycle start 60 min")
    assert restores == []

    (tmp_path / "beyond").mkdir()
    paused, _, _, restores = await _capped_queue(
        tmp_path / "beyond", {"F01-R": WINDOW}, datetime(2026, 12, 9, 16, 59, 59, tzinfo=timezone.utc)
    )
    state = await paused.tick()
    assert state.phase == "paused"
    assert "by more than 60 min" in state.reason
    assert restores == []
