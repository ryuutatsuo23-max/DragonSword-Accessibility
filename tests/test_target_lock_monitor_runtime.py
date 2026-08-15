from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import (
    ApplicationShell,
    _TargetLockMonitorApplicationResources,
    _validate_live_metadata,
    parse_args,
)
from dragonsword_accessibility.services.configuration import ConfigurationService
import tempfile
from dragonsword_accessibility.memory.active_slot import ActiveSlotObservationProfile
from dragonsword_accessibility.memory.build_validation import BuildProfile
from dragonsword_accessibility.memory.target_lock import TargetObservationProfile
from dragonsword_accessibility.models import (
    ObservationLeaseState,
    TargetLockFact,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
)
from dragonsword_accessibility.services.observation_lease import (
    ObservationLeaseCoordinator,
    _AcquisitionOutcome,
    _AcquisitionResult,
    _ReleaseOutcome,
    _ReleaseResult,
)
from dragonsword_accessibility.services.target_lock_monitor import (
    APPROVED_TARGET_LOCK_MONITOR_POLICY,
    _ScheduledTickToken,
)
from dragonsword_accessibility.services.target_lock_monitor_runtime import (
    QtTargetLockScheduler,
    TargetLockMonitorRuntime,
)
from dragonsword_accessibility.services.target_lock_session_worker import (
    TargetLockSessionWorker,
    _CleanupOutcome,
    _CleanupResult,
    _StartupResult,
)
from dragonsword_accessibility.ui.main_window import MainWindow
from dragonsword_accessibility.app import build_engine


def profiles() -> tuple[
    BuildProfile,
    ActiveSlotObservationProfile,
    TargetObservationProfile,
]:
    build = BuildProfile(
        1,
        "Synthetic build",
        "FakeGame.exe",
        "FakeGame.exe",
        123,
        "a" * 64,
    )
    active = ActiveSlotObservationProfile.parse(
        {
            "format_version": 1,
            "build_executable_sha256": build.executable_sha256,
            "gworld_rva": "0x100",
            "current_pc_index_base": 0,
            "offsets": {
                "world_owning_game_instance": "0x120",
                "game_instance_local_players": "0x128",
                "local_player_player_controller": "0x130",
                "controller_pawn": "0x138",
                "controller_acknowledged_pawn": "0x140",
                "controller_current_pc_index": "0x148",
                "controller_first_pc": "0x150",
                "controller_second_pc": "0x158",
                "controller_third_pc": "0x160",
            },
        }
    )
    target = TargetObservationProfile.parse(
        {
            "format_version": 1,
            "build_executable_sha256": build.executable_sha256,
            "offsets": {
                "field_character_targeting_component_v2": "0x168",
                "targeting_component_lock_on_target": "0x170",
            },
        }
    )
    return build, active, target


class FakeScheduler:
    def __init__(self) -> None:
        self.entries: list[tuple[int, object, object]] = []

    def schedule(self, delay_ns: int, token: object, callback: object) -> bool:
        self.entries.append((delay_ns, token, callback))
        return True

    def cancel(self, token: object) -> None:
        self.entries = [entry for entry in self.entries if entry[1] != token]


class FakeWorker:
    def __init__(self) -> None:
        self.start_request: object | None = None
        self.start_callback: object | None = None
        self.stop_request: object | None = None
        self.stop_callback: object | None = None

    def start(self, request: object, callback: object) -> bool:
        self.start_request = request
        self.start_callback = callback
        return True

    def submit(self, _request: object, _callback: object) -> bool:
        return True

    def stop(self, request: object, callback: object) -> bool:
        self.stop_request = request
        self.stop_callback = callback
        return True


class SyncLeaseBackend:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def request_acquire(self, generation: int, callback: object) -> bool:
        self.events.append("lease acquire")
        return callback(_AcquisitionResult(generation, _AcquisitionOutcome.ACQUIRED)) is True

    def request_release(self, generation: int, callback: object) -> bool:
        self.events.append("lease release")
        return callback(_ReleaseResult(generation, _ReleaseOutcome.RELEASED)) is True


class RecordingLease(ObservationLeaseCoordinator):
    def __init__(self, events: list[str], **kwargs: object) -> None:
        self.events = events
        super().__init__(**kwargs)

    def claim_protected_owner(self) -> int | None:
        self.events.append("owner claim")
        return super().claim_protected_owner()

    def stop(self) -> bool:
        self.events.append("lease stop")
        return super().stop()

    def owner_cleanup_complete(self, generation: int, succeeded: bool) -> bool:
        self.events.append("owner acknowledge")
        return super().owner_cleanup_complete(generation, succeeded)


class FakeApplication:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def quit(self) -> None:
        self.events.append("quit")


class FakeMonitor:
    def __init__(self, sink: object, events: list[str]) -> None:
        self.sink = sink
        self.events = events

    def start(self, *, session_generation: int) -> bool:
        self.events.append("monitor start")
        self.sink(
            TargetLockMonitorStatus(
                TargetLockMonitorState.WAITING,
                TargetLockMonitorReason.WAITING,
                None,
                False,
            ),
            None,
        )
        return type(session_generation) is int

    def stop(self, reason: TargetLockMonitorReason) -> bool:
        self.events.append("monitor stop")
        self.sink(
            TargetLockMonitorStatus(
                TargetLockMonitorState.STOPPING,
                reason,
                None,
                True,
            ),
            None,
        )
        self.sink(
            TargetLockMonitorStatus(
                TargetLockMonitorState.STOPPED,
                reason,
                None,
                False,
            ),
            None,
        )
        return True

    def current_fact(self) -> None:
        return None


class TargetLockMonitorRuntimeTests(unittest.TestCase):
    REQUIRED = [
        "--monitor-target-lock",
        "--build-profile",
        "build.json",
        "--verify-read-path",
        "--observation-profile",
        "active.json",
        "--target-observation-profile",
        "target.json",
    ]

    def test_cli_is_explicit_requires_profiles_and_excludes_other_modes(self) -> None:
        args = parse_args(self.REQUIRED)
        self.assertTrue(args.monitor_target_lock)
        self.assertFalse(parse_args([]).monitor_target_lock)
        for flag in (
            "--build-profile",
            "--verify-read-path",
            "--observation-profile",
            "--target-observation-profile",
        ):
            values = list(self.REQUIRED)
            index = values.index(flag)
            del values[index:index + (1 if flag == "--verify-read-path" else 2)]
            with self.subTest(flag=flag), self.assertRaises(SystemExit):
                parse_args(values)
        for conflict in (
            ["--smoke-test"],
            ["--observe-active-slot"],
            ["--observe-target-lock"],
            ["--measure-target-lock-timing-once", "--timing-target-state", "absent"],
            ["--arm-inactive-combo-signal-candidates"],
        ):
            with self.subTest(conflict=conflict), self.assertRaises(SystemExit):
                parse_args(self.REQUIRED + conflict)

    def test_metadata_loads_only_the_three_exact_build_profiles(self) -> None:
        build, active, target = profiles()
        events: list[str] = []
        with (
            patch.object(BuildProfile, "load", side_effect=lambda _p: events.append("build") or build),
            patch.object(
                ActiveSlotObservationProfile,
                "load",
                side_effect=lambda _p: events.append("active") or active,
            ),
            patch.object(
                TargetObservationProfile,
                "load",
                side_effect=lambda _p: events.append("target") or target,
            ),
        ):
            metadata = _validate_live_metadata(parse_args(self.REQUIRED))
        self.assertEqual(events, ["build", "active", "target"])
        self.assertIs(metadata.build_profile, build)
        self.assertIs(metadata.active_profile, active)
        self.assertIs(metadata.target_profile, target)

    def test_runtime_is_lazy_uses_approved_policy_and_cleans_once(self) -> None:
        build, active, target = profiles()
        scheduler = FakeScheduler()
        worker = FakeWorker()
        constructions: list[str] = []
        statuses: list[TargetLockMonitorStatus] = []
        runtime = TargetLockMonitorRuntime(
            profile=build,
            active_profile=active,
            target_profile=target,
            locator=object(),
            handle_backend=object(),
            foreground_service=object(),
            scheduler=scheduler,
            control_dispatcher=lambda delivery: True,
            worker_factory=lambda: constructions.append("worker") or worker,
            monotonic_clock=lambda: 10,
            sink=lambda status, _fact: statuses.append(status),
        )
        self.assertEqual(constructions, [])
        self.assertTrue(runtime.start(session_generation=7))
        self.assertEqual(constructions, ["worker"])
        request = worker.start_request
        worker.start_callback(  # type: ignore[operator]
            _StartupResult(
                request.monitor_generation,  # type: ignore[attr-defined]
                request.session_generation,  # type: ignore[attr-defined]
                TargetLockMonitorReason.WAITING,
            )
        )
        self.assertEqual(
            scheduler.entries[0][0],
            APPROVED_TARGET_LOCK_MONITOR_POLICY.initial_delay_ns,
        )
        self.assertTrue(runtime.stop(TargetLockMonitorReason.USER_STOP))
        cleanup = worker.stop_request
        worker.stop_callback(  # type: ignore[operator]
            _CleanupResult(
                cleanup.monitor_generation,  # type: ignore[attr-defined]
                cleanup.session_generation,  # type: ignore[attr-defined]
                _CleanupOutcome.COMPLETED,
            )
        )
        self.assertIs(statuses[-1].state, TargetLockMonitorState.STOPPED)
        self.assertIs(statuses[-1].reason, TargetLockMonitorReason.USER_STOP)

    def test_default_worker_construction_is_lazy_bounded_and_side_effect_free(self) -> None:
        build, active, target = profiles()
        runtime = TargetLockMonitorRuntime(
            profile=build,
            active_profile=active,
            target_profile=target,
            locator=SimpleNamespace(),
            handle_backend=SimpleNamespace(),
            foreground_service=SimpleNamespace(),
            scheduler=FakeScheduler(),
            control_dispatcher=lambda delivery: True,
            monotonic_clock=lambda: 10,
            sink=lambda _status, _fact: None,
        )
        worker = runtime._new_worker()
        self.assertIs(type(worker), TargetLockSessionWorker)
        with self.assertRaises(RuntimeError):
            runtime._new_worker()

    def test_runtime_source_has_no_automation_input_capture_or_persistence(self) -> None:
        source = (
            Path("src/dragonsword_accessibility/services/")
            / "target_lock_monitor_runtime.py"
        ).read_text(encoding="utf-8")
        for forbidden in (
            "SendInput",
            "write_process",
            "WriteProcessMemory",
            "screenshot",
            "capture",
            "OCR",
            "open(",
            "write_text",
            "write_bytes",
            "sleep(",
            "poll",
            "retry",
            "subprocess",
        ):
            self.assertNotIn(forbidden, source)

    def test_qt_scheduler_rounds_up_owns_one_token_and_cancels_exactly(self) -> None:
        QApplication.instance() or QApplication([])
        scheduler = QtTargetLockScheduler()
        token = _ScheduledTickToken(1, 2, 3, 4)
        other = _ScheduledTickToken(1, 2, 4, 5)
        delivered: list[object] = []
        self.assertTrue(scheduler.schedule(100_000_001, token, delivered.append))
        self.assertEqual(scheduler._timer.interval(), 101)
        self.assertFalse(scheduler.schedule(1, other, delivered.append))
        scheduler.cancel(other)
        self.assertTrue(scheduler._timer.isActive())
        scheduler.cancel(token)
        self.assertFalse(scheduler._timer.isActive())

    def test_application_owner_orders_f9_cleanup_before_release(self) -> None:
        build, active, target = profiles()
        events: list[str] = []
        args = parse_args(self.REQUIRED)

        def monitor_factory(owner: object, *_args: object) -> FakeMonitor:
            events.append("monitor construct")
            return FakeMonitor(owner.monitor_status_changed, events)  # type: ignore[attr-defined]

        with (
            patch.object(BuildProfile, "load", return_value=build),
            patch.object(ActiveSlotObservationProfile, "load", return_value=active),
            patch.object(TargetObservationProfile, "load", return_value=target),
            redirect_stderr(io.StringIO()),
        ):
            owner = _TargetLockMonitorApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                args,
                lease_backend_factory=lambda: SyncLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingLease(
                    events, **kwargs
                ),
                monitor_factory=monitor_factory,
            )
            self.assertTrue(owner.start())
            owner.emergency_stop()
        self.assertTrue(owner.shutdown())
        self.assertEqual(
            events,
            [
                "lease acquire",
                "owner claim",
                "monitor construct",
                "monitor start",
                "lease stop",
                "monitor stop",
                "owner acknowledge",
                "lease release",
                "quit",
            ],
        )

    def test_cleaned_construction_failure_is_never_reported_as_started(self) -> None:
        build, active, target = profiles()
        events: list[str] = []
        args = parse_args(self.REQUIRED)

        def refuse_monitor(*_args: object) -> object:
            raise RuntimeError("synthetic construction refusal")

        stderr = io.StringIO()
        with (
            patch.object(BuildProfile, "load", return_value=build),
            patch.object(ActiveSlotObservationProfile, "load", return_value=active),
            patch.object(TargetObservationProfile, "load", return_value=target),
            redirect_stderr(stderr),
        ):
            owner = _TargetLockMonitorApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                args,
                lease_backend_factory=lambda: SyncLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingLease(
                    events, **kwargs
                ),
                monitor_factory=refuse_monitor,
            )
            self.assertFalse(owner.start())
            self.assertFalse(owner.shutdown())
        self.assertEqual(stderr.getvalue().count('"status":"failed"'), 1)
        self.assertEqual(
            events,
            [
                "lease acquire",
                "owner claim",
                "lease stop",
                "owner acknowledge",
                "lease release",
                "quit",
            ],
        )

    def test_main_window_f9_keeps_engine_stop_and_calls_monitor_stop(self) -> None:
        QApplication.instance() or QApplication([])
        calls: list[str] = []
        engine = build_engine()
        window = MainWindow(
            engine,
            emergency_stop_callback=lambda: calls.append("monitor stop"),
        )
        window._emergency_stop()
        self.assertEqual(calls, ["monitor stop"])
        self.assertIn("F9 emergency stop", engine.snapshot().last_event)
        window.close()

    def test_main_window_replaces_sanitized_monitor_status_and_fact(self) -> None:
        QApplication.instance() or QApplication([])
        window = MainWindow(build_engine(), target_lock_monitoring=True)

        window.show_target_lock_monitor_status(
            TargetLockMonitorStatus(
                TargetLockMonitorState.READING,
                TargetLockMonitorReason.READING,
                None,
                False,
            ),
            None,
        )
        self.assertEqual(
            window._target_lock_monitor_status_value.text(), "Running"
        )
        self.assertEqual(
            window._target_lock_monitor_fact_value.text(),
            "Unavailable",
        )

        fact = TargetLockFact(TargetLockFactState.PRESENT, 101, 2, 3, 4)
        window.show_target_lock_monitor_status(
            TargetLockMonitorStatus(
                TargetLockMonitorState.WAITING,
                TargetLockMonitorReason.TARGET_PRESENT,
                TargetLockFactState.PRESENT,
                False,
            ),
            fact,
        )
        self.assertEqual(
            window._target_lock_monitor_status_value.text(),
            "Running",
        )
        self.assertEqual(window._target_lock_monitor_fact_value.text(), "Present")
        self.assertNotIn("101", window._target_lock_monitor_fact_value.text())

        absent_fact = TargetLockFact(TargetLockFactState.ABSENT, 102, 2, 3, 5)
        window.show_target_lock_monitor_status(
            TargetLockMonitorStatus(
                TargetLockMonitorState.WAITING,
                TargetLockMonitorReason.TARGET_ABSENT,
                TargetLockFactState.ABSENT,
                False,
            ),
            absent_fact,
        )
        self.assertEqual(
            window._target_lock_monitor_status_value.text(),
            "Running",
        )
        self.assertEqual(window._target_lock_monitor_fact_value.text(), "Absent")

        window.show_target_lock_monitor_status(
            TargetLockMonitorStatus(
                TargetLockMonitorState.STOPPED,
                TargetLockMonitorReason.FOREGROUND_ERROR,
                None,
                False,
            ),
            None,
        )
        self.assertEqual(
            window._target_lock_monitor_status_value.text(),
            "Unavailable",
        )
        self.assertEqual(
            window._target_lock_monitor_fact_value.text(),
            "Unavailable",
        )
        window.close()

    def test_application_shell_monitor_branch_is_explicit_and_publishes_status(self) -> None:
        application = QApplication.instance() or QApplication([])
        build, active, target = profiles()
        events: list[str] = []
        args = parse_args(self.REQUIRED)

        def monitor_factory(owner: object, *_args: object) -> FakeMonitor:
            return FakeMonitor(owner.monitor_status_changed, events)  # type: ignore[attr-defined]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(BuildProfile, "load", return_value=build),
            patch.object(ActiveSlotObservationProfile, "load", return_value=active),
            patch.object(TargetObservationProfile, "load", return_value=target),
        ):
            shell = ApplicationShell(
                application,
                args,
                configuration=ConfigurationService(Path(directory) / "config"),
                lease_backend_factory=lambda: SyncLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingLease(
                    events, **kwargs
                ),
                monitor_factory=monitor_factory,
            )
            shell.show()
            self.assertIsNotNone(shell.diagnostic_window)
            self.assertIs(
                shell.target_lock_monitor_status.state,  # type: ignore[union-attr]
                TargetLockMonitorState.WAITING,
            )
            self.assertIsNone(shell.current_target_lock_fact)
            self.assertEqual(
                shell.diagnostic_window._target_lock_monitor_status_value.text(),  # type: ignore[union-attr]
                "Running",
            )
            self.assertEqual(
                shell.diagnostic_window._target_lock_monitor_fact_value.text(),  # type: ignore[union-attr]
                "Unavailable",
            )
            shell.diagnostic_window._emergency_stop()  # type: ignore[union-attr]
            self.assertTrue(shell.shutdown())
            shell.diagnostic_window.close()  # type: ignore[union-attr]
        application.setQuitOnLastWindowClosed(True)


if __name__ == "__main__":
    unittest.main()
