from __future__ import annotations

import ctypes
from ctypes import wintypes
from contextlib import redirect_stderr
from dataclasses import fields
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import build_engine, parse_args
from tests.test_observation_lease_wiring import build_leased_engine
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.build_validation import ExecutableIdentity
from dragonsword_accessibility.memory.process import READ_ONLY_PROCESS_ACCESS
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationReason,
    ReadPathVerificationResult,
)
from dragonsword_accessibility.memory.reader import (
    MemoryReadReason,
    MemoryReadResult,
    MemoryReadState,
)
from dragonsword_accessibility.models import (
    ArmedInactiveComboReason,
    ArmedInactiveComboState,
    BuildValidationState,
    ComboSampleStability,
    ForegroundGateReason,
    InactiveComboSignalCandidateReason,
    InactiveComboSignalCandidateResult,
    InactiveComboSignalCandidateStatus,
    ReadPathVerificationState,
)
from dragonsword_accessibility.services.armed_inactive_combo import (
    COUNTDOWN_MS,
    MAX_TIMER_LATENESS_MS,
    MAX_TRANSACTION_MS,
    READY_WINDOW_MS,
    ArmedInactiveComboCoordinator,
)
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.services.qt_timer import QtSingleShotTimer
from dragonsword_accessibility.services.windows_coordination import (
    CueEmissionResult,
    CueEmissionStatus,
    ForegroundCheckResult,
    ForegroundCheckStatus,
    WindowsForegroundIdentityService,
)
from dragonsword_accessibility.ui.main_window import MainWindow


DIGEST_BYTES = b"synthetic executable for armed coordinator"
DIGEST = hashlib.sha256(DIGEST_BYTES).hexdigest()
MODULE_BASE = 0x10000000
PROCESS_ID = 4242


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


class FakeTimer:
    def __init__(self, callback: object) -> None:
        self.callback = callback
        self.starts: list[int] = []
        self.stop_calls = 0
        self.active = False
        self.fail_stop = False

    @property
    def is_active(self) -> bool:
        return self.active

    @property
    def is_single_shot(self) -> bool:
        return True

    def start(self, milliseconds: int) -> None:
        self.starts.append(milliseconds)
        self.active = True

    def stop(self) -> None:
        self.stop_calls += 1
        self.active = False
        if self.fail_stop:
            raise RuntimeError("private timer cleanup failure")

    def fire(self) -> None:
        self.active = False
        self.callback()


class FakeTimerFactory:
    def __init__(self) -> None:
        self.instances: list[FakeTimer] = []

    def __call__(self, callback: object) -> FakeTimer:
        timer = FakeTimer(callback)
        self.instances.append(timer)
        return timer


class SyntheticLocator:
    def __init__(self, identity: ExecutableIdentity) -> None:
        self.identity = identity
        self.calls = 0

    def locate(self, *_: object) -> ExecutableIdentity:
        self.calls += 1
        return self.identity


class SyntheticBackend:
    def __init__(self) -> None:
        self.handle = object()
        self.open_calls: list[tuple[int, int]] = []
        self.identity_checks = 0
        self.fail_identity_at: int | None = None
        self.close_calls = 0
        self.fail_close = False

    def open_process(self, process_id: int, desired_access: int) -> object:
        self.open_calls.append((process_id, desired_access))
        return self.handle

    def verify_identity(self, *_: object) -> None:
        self.identity_checks += 1
        if self.identity_checks == self.fail_identity_at:
            raise RuntimeError("private identity failure 0xDEADBEEF")

    def read_process_memory(self, *_: object) -> bytes:
        raise AssertionError("coordinator test used a non-injected memory read")

    def close_handle(self, handle: object) -> None:
        self.close_calls += 1
        self.assert_handle(handle)
        if self.fail_close:
            raise RuntimeError("private handle cleanup failure")

    def assert_handle(self, handle: object) -> None:
        if handle is not self.handle:
            raise AssertionError("wrong synthetic handle")


class CountingReader:
    def __init__(self, events: list[str]) -> None:
        self.calls: list[tuple[int, int]] = []
        self.events = events

    def read(self, address: int, length: int) -> MemoryReadResult:
        self.calls.append((address, length))
        self.events.append("rpm")
        payload = b"MZ" if len(self.calls) == 1 and length == 2 else bytes(length)
        return MemoryReadResult(
            MemoryReadState.SUCCESS,
            MemoryReadReason.EXACT_READ,
            "synthetic exact read",
            payload,
        )


class SyntheticForeground:
    def __init__(
        self,
        outcomes: list[ForegroundCheckResult] | None = None,
        events: list[str] | None = None,
    ) -> None:
        self.outcomes = outcomes or [matched(), matched()]
        self.calls: list[int] = []
        self.events = events if events is not None else []

    def check(self, expected_process_id: int) -> ForegroundCheckResult:
        self.calls.append(expected_process_id)
        self.events.append("foreground")
        index = min(len(self.calls) - 1, len(self.outcomes) - 1)
        outcome = self.outcomes[index]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class SyntheticCue:
    def __init__(
        self,
        emitted: bool = True,
        events: list[str] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.emitted = emitted
        self.calls = 0
        self.events = events if events is not None else []
        self.error = error

    def emit(self) -> CueEmissionResult:
        self.calls += 1
        self.events.append("cue")
        if self.error is not None:
            raise self.error
        return CueEmissionResult(
            CueEmissionStatus.EMITTED if self.emitted else CueEmissionStatus.FAILED
        )


class ExplodingDependency:
    def __call__(self, *_: object) -> object:
        raise AssertionError("default startup created an armed dependency")

    def locate(self, *_: object) -> object:
        raise AssertionError("default startup attempted discovery")

    def open_process(self, *_: object) -> object:
        raise AssertionError("default startup attempted handle acquisition")

    def check(self, *_: object) -> object:
        raise AssertionError("default startup attempted foreground access")

    def emit(self) -> object:
        raise AssertionError("default startup attempted cue output")


def matched() -> ForegroundCheckResult:
    return ForegroundCheckResult(
        ForegroundCheckStatus.MATCHED,
        ForegroundGateReason.MATCHED,
    )


def refused(reason: ForegroundGateReason) -> ForegroundCheckResult:
    return ForegroundCheckResult(ForegroundCheckStatus.REFUSED, reason)


class ArmedInactiveComboTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.executable = self.root / "FakeGame.exe"
        self.executable.write_bytes(DIGEST_BYTES)
        self.paths = self._write_profiles()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _write_profiles(self) -> dict[str, Path]:
        paths = {
            "build": self.root / "build.json",
            "active": self.root / "active.json",
            "combo": self.root / "combo.json",
            "signal": self.root / "signal.json",
        }
        paths["build"].write_text(json.dumps({
            "format_version": 1,
            "label": "Synthetic armed build",
            "process_name": "FakeGame.exe",
            "module_name": "FakeGame.exe",
            "executable_size": len(DIGEST_BYTES),
            "executable_sha256": DIGEST,
        }), encoding="utf-8")
        paths["active"].write_text(json.dumps({
            "format_version": 1,
            "build_executable_sha256": DIGEST,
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
        }), encoding="utf-8")
        paths["combo"].write_text(json.dumps({
            "format_version": 1,
            "label": "Synthetic combo",
            "build_executable_sha256": DIGEST,
            "combo_component_offset": "0x178",
            "expected_class_name": "DsPCComboComponent",
            "uobject": {
                "class_private_offset": "0x10",
                "name_private_offset": "0x18",
                "outer_private_offset": "0x20",
            },
            "fname": {
                "size": "0x8",
                "comparison_index_offset": "0x0",
                "number_offset": "0x4",
            },
            "pool": {
                "gnames_rva": "0x200",
                "current_block_offset": "0x8",
                "current_byte_cursor_offset": "0xc",
                "blocks_offset": "0x10",
                "block_offset_bits": 16,
            },
            "entry": {
                "stride": 2,
                "header_offset": 0,
                "length_shift": 6,
                "length_mask": "0x3ff",
                "wide_mask": "0x1",
                "payload_gap": 0,
            },
        }), encoding="utf-8")
        paths["signal"].write_text(json.dumps({
            "format_version": 1,
            "label": "Synthetic signal",
            "build_executable_sha256": DIGEST,
            "candidate_a_offset": "0x180",
            "candidate_b_offset": "0x181",
        }), encoding="utf-8")
        return paths

    def _identity(self) -> ExecutableIdentity:
        return ExecutableIdentity(
            PROCESS_ID,
            "FakeGame.exe",
            "FakeGame.exe",
            self.executable,
            creation_time=123456,
            module_base=MODULE_BASE,
        )

    def _coordinator(
        self,
        *,
        foreground: SyntheticForeground | None = None,
        cue: SyntheticCue | None = None,
        transaction_ms: float = 0,
        observation_status: InactiveComboSignalCandidateStatus = (
            InactiveComboSignalCandidateStatus.OBSERVED
        ),
        verify_raises: bool = False,
        observe_raises: bool = False,
        global_hotkey_mode: bool = False,
    ) -> tuple[
        ArmedInactiveComboCoordinator,
        FakeClock,
        FakeTimer,
        SyntheticBackend,
        CountingReader,
        SyntheticForeground,
        SyntheticCue,
    ]:
        clock = FakeClock()
        timer_factory = FakeTimerFactory()
        events: list[str] = []
        reader = CountingReader(events)
        foreground = foreground or SyntheticForeground(events=events)
        cue = cue or SyntheticCue(events=events)
        backend = SyntheticBackend()

        def verify(session: object, factory: object) -> ReadPathVerificationResult:
            events.append("pe")
            if verify_raises:
                raise RuntimeError("private verifier exception 0xDEADBEEF")
            result = factory(session).read(MODULE_BASE, 2)
            self.assertTrue(result.succeeded)
            return ReadPathVerificationResult(
                ReadPathVerificationState.VERIFIED,
                ReadPathVerificationReason.PE_SIGNATURE_MATCH,
                "synthetic verified",
            )

        def observe(*args: object) -> InactiveComboSignalCandidateResult:
            events.append("observation")
            if observe_raises:
                raise RuntimeError("private observation exception 0xDEADBEEF")
            factory = args[-1]
            session = args[0]
            for index in range(40):
                factory(session).read(0x10000 + index * 8, 1)
            clock.value += transaction_ms / 1000
            if observation_status is InactiveComboSignalCandidateStatus.OBSERVED:
                return InactiveComboSignalCandidateResult(
                    observation_status,
                    InactiveComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
                    2,
                    ComboSampleStability.STABLE,
                    -1,
                    2,
                )
            return InactiveComboSignalCandidateResult(
                observation_status,
                InactiveComboSignalCandidateReason.COMPONENT_PROOF_FAILED,
                None,
                ComboSampleStability.NOT_OBSERVED,
                None,
                None,
            )

        coordinator = ArmedInactiveComboCoordinator(
            timer_factory=timer_factory,
            clock=clock,
            foreground_service=foreground,
            cue_service=cue,
            reader_factory=lambda _: reader,
            read_path_verifier=verify,
            inactive_observer=observe,
            global_hotkey_mode=global_hotkey_mode,
        )
        coordinator.prepare(
            build_profile_path=self.paths["build"],
            active_profile_path=self.paths["active"],
            combo_profile_path=self.paths["combo"],
            signal_profile_path=self.paths["signal"],
            inactive_party_slot=2,
            locator=SyntheticLocator(self._identity()),
            handle_backend=backend,
        )
        return (
            coordinator,
            clock,
            timer_factory.instances[0],
            backend,
            reader,
            foreground,
            cue,
        )

    def _arm_and_fire(
        self,
        coordinator: ArmedInactiveComboCoordinator,
        clock: FakeClock,
        timer: FakeTimer,
        *,
        lateness_ms: float = 0,
    ) -> None:
        coordinator.ui_ready()
        self.assertTrue(coordinator.arm())
        clock.value = COUNTDOWN_MS / 1000 + lateness_ms / 1000
        timer.fire()

    def test_default_startup_creates_no_armed_or_live_dependency(self) -> None:
        exploding = ExplodingDependency()
        engine = build_engine(
            locator=exploding,
            handle_backend=exploding,
            timer_factory=exploding,
            foreground_service=exploding,
            cue_service=exploding,
            reader_factory=exploding,
        )
        try:
            result = engine.snapshot().memory.armed_inactive_combo
            self.assertEqual(result.state, ArmedInactiveComboState.NOT_REQUESTED)
            self.assertEqual(
                engine.snapshot().memory.build_validation,
                BuildValidationState.NOT_CONNECTED,
            )
        finally:
            engine.shutdown()

    def test_build_engine_armed_wiring_defers_every_memory_read_until_callback(self) -> None:
        timer_factory = FakeTimerFactory()
        backend = SyntheticBackend()
        locator = SyntheticLocator(self._identity())
        exploding_reader = ExplodingDependency()
        engine = build_leased_engine(
            self.paths["build"],
            verify_read_path_requested=True,
            observation_profile=self.paths["active"],
            combo_verifier_profile=self.paths["combo"],
            combo_signal_candidate_profile=self.paths["signal"],
            inactive_party_slot=2,
            arm_inactive_combo_signal_candidates_requested=True,
            locator=locator,
            handle_backend=backend,
            reader_factory=exploding_reader,
            timer_factory=timer_factory,
            clock=FakeClock(),
            foreground_service=SyntheticForeground(),
            cue_service=SyntheticCue(),
        )
        try:
            self.assertEqual(
                engine.snapshot().memory.armed_inactive_combo.state,
                ArmedInactiveComboState.READY,
            )
            self.assertEqual(timer_factory.instances[0].starts, [])
            self.assertEqual(backend.open_calls, [(PROCESS_ID, READ_ONLY_PROCESS_ACCESS)])
            engine.armed_ui_ready()
            self.assertEqual(timer_factory.instances[0].starts, [READY_WINDOW_MS])
        finally:
            engine.shutdown()
        self.assertEqual(backend.close_calls, 1)

    def test_cli_requires_every_profile_slot_and_deferred_verification_flag(self) -> None:
        valid = [
            "--build-profile", "build.json",
            "--verify-read-path",
            "--observation-profile", "active.json",
            "--combo-verifier-profile", "combo.json",
            "--combo-signal-candidate-profile", "signal.json",
            "--inactive-party-slot", "2",
            "--arm-inactive-combo-signal-candidates",
        ]
        args = parse_args(valid)
        self.assertTrue(args.arm_inactive_combo_signal_candidates)
        self.assertEqual(args.inactive_party_slot, 2)
        removable = (
            ("--build-profile", "build.json"),
            ("--verify-read-path",),
            ("--observation-profile", "active.json"),
            ("--combo-verifier-profile", "combo.json"),
            ("--combo-signal-candidate-profile", "signal.json"),
            ("--inactive-party-slot", "2"),
        )
        for removed in removable:
            command = list(valid)
            for value in removed:
                command.remove(value)
            with self.subTest(removed=removed), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(command)

    def test_cli_is_mutually_exclusive_with_every_existing_mode(self) -> None:
        base = [
            "--build-profile", "build.json", "--verify-read-path",
            "--observation-profile", "active.json",
            "--combo-verifier-profile", "combo.json",
            "--combo-signal-candidate-profile", "signal.json",
            "--inactive-party-slot", "2",
            "--arm-inactive-combo-signal-candidates",
        ]
        modes = (
            ["--observe-active-slot"],
            ["--observe-target-lock", "--target-observation-profile", "target.json"],
            ["--verify-active-combo-component"],
            ["--observe-combo-signal-candidates"],
            ["--observe-inactive-combo-signal-candidates"],
        )
        for mode in modes:
            with self.subTest(mode=mode), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(base + mode)

    def test_invalid_programmatic_and_cli_slots_are_refused(self) -> None:
        for slot in (True, False, 0, -1, 4, 1.5, "2", None):
            coordinator, *_ = self._coordinator()
            coordinator.cancel()
            timer_factory = FakeTimerFactory()
            refused_coordinator = ArmedInactiveComboCoordinator(
                timer_factory=timer_factory,
                clock=FakeClock(),
                foreground_service=SyntheticForeground(),
                cue_service=SyntheticCue(),
            )
            backend = SyntheticBackend()
            refused_coordinator.prepare(
                build_profile_path=self.paths["build"],
                active_profile_path=self.paths["active"],
                combo_profile_path=self.paths["combo"],
                signal_profile_path=self.paths["signal"],
                inactive_party_slot=slot,
                locator=SyntheticLocator(self._identity()),
                handle_backend=backend,
            )
            self.assertEqual(
                refused_coordinator.result().state,
                ArmedInactiveComboState.REFUSED,
            )
            self.assertEqual(backend.open_calls, [])
        for slot in ("0", "4", "-1"):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(["--inactive-party-slot", slot])

    def test_state_transitions_are_exact_and_terminal_states_are_immutable(self) -> None:
        coordinator, clock, timer, backend, *_ = self._coordinator()
        self.assertEqual(
            coordinator.state_history,
            (
                ArmedInactiveComboState.NOT_REQUESTED,
                ArmedInactiveComboState.VALIDATING,
                ArmedInactiveComboState.READY,
            ),
        )
        self._arm_and_fire(coordinator, clock, timer)
        self.assertEqual(
            coordinator.state_history,
            (
                ArmedInactiveComboState.NOT_REQUESTED,
                ArmedInactiveComboState.VALIDATING,
                ArmedInactiveComboState.READY,
                ArmedInactiveComboState.COUNTDOWN,
                ArmedInactiveComboState.RUNNING,
                ArmedInactiveComboState.COMPLETED,
            ),
        )
        history = coordinator.state_history
        coordinator.arm(); coordinator.cancel(); timer.fire()
        self.assertEqual(coordinator.state_history, history)
        self.assertEqual(backend.close_calls, 1)

    def test_public_result_keeps_slot_private_until_complete_success(self) -> None:
        coordinator, clock, timer, *_ = self._coordinator()
        self.assertEqual(
            [field.name for field in fields(type(coordinator.result()))],
            [
                "state",
                "reason",
                "selected_party_slot",
                "proof_stability",
                "candidate_a",
                "candidate_b",
                "transaction_ms",
                "foreground_status",
                "foreground_reason",
                "cue_status",
            ],
        )
        self.assertIsNone(coordinator.result().selected_party_slot)
        coordinator.ui_ready()
        self.assertIsNone(coordinator.result().selected_party_slot)
        self.assertTrue(coordinator.arm())
        self.assertIsNone(coordinator.result().selected_party_slot)
        clock.value = COUNTDOWN_MS / 1000
        timer.fire()
        self.assertEqual(coordinator.result().selected_party_slot, 2)

    def test_ui_readiness_starts_exactly_one_60000_ms_schedule(self) -> None:
        coordinator, _, timer, *_ = self._coordinator()
        self.assertEqual(timer.starts, [])
        self.assertFalse(coordinator.arm())
        coordinator.ui_ready()
        coordinator.ui_ready()
        self.assertEqual(timer.starts, [READY_WINDOW_MS])
        self.assertTrue(timer.active)

    def test_arm_reuses_same_timer_for_exact_2000_ms_and_second_arm_is_inert(self) -> None:
        coordinator, _, timer, *_ = self._coordinator()
        coordinator.ui_ready()
        self.assertTrue(coordinator.arm())
        starts = list(timer.starts)
        self.assertFalse(coordinator.arm())
        self.assertEqual(timer.starts, [READY_WINDOW_MS, COUNTDOWN_MS])
        self.assertEqual(timer.starts, starts)
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.COUNTDOWN)

    def test_expiry_closes_once_with_zero_reads_and_stale_callback_is_inert(self) -> None:
        coordinator, _, timer, backend, reader, foreground, cue = self._coordinator()
        coordinator.ui_ready()
        timer.fire()
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.EXPIRED)
        self.assertEqual(backend.close_calls, 1)
        self.assertEqual(reader.calls, [])

    def test_arm_at_ready_deadline_expires_before_countdown_or_reads(self) -> None:
        coordinator, clock, timer, backend, reader, foreground, cue = self._coordinator()
        coordinator.ui_ready()
        clock.value = READY_WINDOW_MS / 1000
        self.assertFalse(coordinator.arm())
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.EXPIRED)
        self.assertEqual(timer.starts, [READY_WINDOW_MS])
        self.assertEqual(backend.close_calls, 1)
        self.assertEqual(reader.calls, [])
        self.assertEqual(foreground.calls, [])
        self.assertEqual(cue.calls, 0)
        self.assertEqual(foreground.calls, [])
        self.assertEqual(cue.calls, 0)
        timer.fire()
        self.assertEqual(backend.close_calls, 1)
        self.assertEqual(reader.calls, [])

    def test_cancel_f9_f10_and_window_close_stop_timer_and_close_once(self) -> None:
        application = QApplication.instance() or QApplication([])
        for action in ("cancel", "f9", "f10", "close"):
            with self.subTest(action=action):
                coordinator, _, timer, backend, reader, *_ = self._coordinator()
                service = BuildValidationMemoryService(
                    coordinator.session,
                    armed_coordinator=coordinator,
                )
                engine = CombatEngine(service, DisabledInputService())
                window = MainWindow(engine)
                window.show(); application.processEvents()
                self.assertEqual(timer.starts, [READY_WINDOW_MS])
                if action == "cancel":
                    engine.cancel_armed_inactive_combo()
                elif action == "f9":
                    engine.emergency_stop()
                elif action == "f10":
                    QTest.keyClick(window, Qt.Key.Key_F10)
                    application.processEvents()
                else:
                    window.close(); application.processEvents()
                if action in {"cancel", "f9"}:
                    window.close(); application.processEvents()
                self.assertFalse(timer.active)
                self.assertEqual(backend.close_calls, 1)
                self.assertEqual(reader.calls, [])

    def test_timer_lateness_exact_boundary_and_above_boundary(self) -> None:
        accepted = self._coordinator()
        self._arm_and_fire(
            accepted[0], accepted[1], accepted[2],
            lateness_ms=MAX_TIMER_LATENESS_MS,
        )
        self.assertEqual(accepted[0].result().state, ArmedInactiveComboState.COMPLETED)
        self.assertEqual(len(accepted[4].calls), 41)

        late = self._coordinator()
        self._arm_and_fire(
            late[0], late[1], late[2],
            lateness_ms=MAX_TIMER_LATENESS_MS + 0.001,
        )
        self.assertEqual(late[0].result().reason, ArmedInactiveComboReason.TIMER_LATE)
        self.assertEqual(late[4].calls, [])
        self.assertEqual(late[3].close_calls, 1)

    def test_early_timer_delivery_refuses_with_zero_reads(self) -> None:
        coordinator, clock, timer, backend, reader, foreground, cue = self._coordinator()
        coordinator.ui_ready()
        self.assertTrue(coordinator.arm())
        clock.value = COUNTDOWN_MS / 1000 - 0.001
        timer.fire()
        self.assertEqual(coordinator.result().reason, ArmedInactiveComboReason.TIMER_EARLY)
        self.assertEqual(reader.calls, [])
        self.assertEqual(foreground.calls, [])
        self.assertEqual(cue.calls, 0)
        self.assertEqual(backend.close_calls, 1)

    def test_cleanup_exceptions_still_make_terminal_callback_inert(self) -> None:
        coordinator, _, timer, backend, reader, foreground, cue = self._coordinator()
        coordinator.ui_ready()
        timer.fail_stop = True
        backend.fail_close = True
        self.assertTrue(coordinator.cancel())
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.ERROR)
        self.assertEqual(backend.close_calls, 1)
        timer.fire()
        self.assertEqual(backend.close_calls, 1)
        self.assertEqual(reader.calls, [])
        self.assertEqual(foreground.calls, [])
        self.assertEqual(cue.calls, 0)

    def test_reentrant_terminal_callback_cannot_repeat_physical_cleanup(self) -> None:
        coordinator, _, timer, backend, _, _, _ = self._coordinator()

        def reenter() -> bool:
            self.assertTrue(coordinator.cancel())
            return True

        coordinator.add_terminal_listener(reenter)
        self.assertTrue(coordinator.cancel())
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.CANCELLED)
        self.assertEqual(timer.stop_calls, 1)
        self.assertEqual(backend.close_calls, 1)
        self.assertTrue(coordinator.close())
        self.assertEqual(timer.stop_calls, 1)
        self.assertEqual(backend.close_calls, 1)

    def test_arm_timer_stop_failure_refuses_and_closes_once(self) -> None:
        coordinator, _, timer, backend, reader, foreground, cue = self._coordinator()
        coordinator.ui_ready()
        timer.fail_stop = True
        self.assertFalse(coordinator.arm())
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.ERROR)
        self.assertEqual(backend.close_calls, 1)
        timer.fire()
        self.assertEqual(backend.close_calls, 1)
        self.assertEqual(reader.calls, [])
        self.assertEqual(foreground.calls, [])
        self.assertEqual(cue.calls, 0)

    def test_identity_failure_refuses_before_foreground_cue_or_reads(self) -> None:
        coordinator, clock, timer, backend, reader, foreground, cue = self._coordinator()
        backend.fail_identity_at = 3
        self._arm_and_fire(coordinator, clock, timer)
        self.assertEqual(coordinator.result().reason, ArmedInactiveComboReason.IDENTITY_CHANGED)
        self.assertEqual(foreground.calls, [])
        self.assertEqual(cue.calls, 0)
        self.assertEqual(reader.calls, [])
        self.assertEqual(backend.close_calls, 1)

    def test_pre_foreground_categories_refuse_with_zero_reads(self) -> None:
        reasons = (
            ForegroundGateReason.NULL_WINDOW,
            ForegroundGateReason.ZERO_PROCESS,
            ForegroundGateReason.MISMATCH,
            ForegroundGateReason.API_FAILURE,
            ForegroundGateReason.UNSUPPORTED_OS,
            ForegroundGateReason.UNEXPECTED_FAILURE,
        )
        for reason in reasons:
            with self.subTest(reason=reason):
                foreground = SyntheticForeground([refused(reason)])
                coordinator, clock, timer, backend, reader, _, cue = self._coordinator(
                    foreground=foreground
                )
                self._arm_and_fire(coordinator, clock, timer)
                result = coordinator.result()
                self.assertEqual(
                    result.reason,
                    ArmedInactiveComboReason.FOREGROUND_PRECHECK_FAILED,
                )
                self.assertEqual(result.foreground_reason, reason)
                self.assertEqual(reader.calls, [])
                self.assertEqual(cue.calls, 0)
                self.assertEqual(backend.close_calls, 1)

    def test_cue_failure_refuses_with_zero_reads(self) -> None:
        cue = SyntheticCue(False)
        coordinator, clock, timer, backend, reader, foreground, _ = self._coordinator(
            cue=cue
        )
        self._arm_and_fire(coordinator, clock, timer)
        self.assertEqual(coordinator.result().reason, ArmedInactiveComboReason.CUE_FAILED)
        self.assertEqual(reader.calls, [])
        self.assertEqual(cue.calls, 1)
        self.assertEqual(len(foreground.calls), 1)
        self.assertEqual(backend.close_calls, 1)

    def test_cue_occurs_once_immediately_before_pe_and_success_is_exactly_41_reads(self) -> None:
        coordinator, clock, timer, backend, reader, foreground, cue = self._coordinator()
        self._arm_and_fire(coordinator, clock, timer)
        self.assertEqual(cue.calls, 1)
        self.assertEqual(len(reader.calls), 41)
        self.assertEqual(reader.calls[0], (MODULE_BASE, 2))
        self.assertEqual(reader.events.index("cue") + 1, reader.events.index("pe"))
        self.assertEqual(reader.events[reader.events.index("pe") + 1], "rpm")
        self.assertEqual(len(foreground.calls), 2)
        self.assertEqual(backend.close_calls, 1)

    def test_observation_failure_discards_values_and_closes_once(self) -> None:
        coordinator, clock, timer, backend, reader, *_ = self._coordinator(
            observation_status=InactiveComboSignalCandidateStatus.REFUSED
        )
        self._arm_and_fire(coordinator, clock, timer)
        result = coordinator.result()
        self.assertEqual(result.reason, ArmedInactiveComboReason.OBSERVATION_FAILED)
        self.assertIsNone(result.candidate_a)
        self.assertIsNone(result.candidate_b)
        self.assertEqual(len(reader.calls), 41)
        self.assertEqual(backend.close_calls, 1)

    def test_unexpected_foreground_cue_verifier_and_observer_exceptions_close_once(self) -> None:
        cases = (
            {"foreground": SyntheticForeground([RuntimeError("private foreground")])},
            {"cue": SyntheticCue(error=RuntimeError("private cue"))},
            {"verify_raises": True},
            {"observe_raises": True},
        )
        for options in cases:
            with self.subTest(options=tuple(options)):
                bundle = self._coordinator(**options)
                self._arm_and_fire(bundle[0], bundle[1], bundle[2])
                self.assertEqual(bundle[0].result().state, ArmedInactiveComboState.ERROR)
                self.assertEqual(bundle[3].close_calls, 1)
                text = repr(bundle[0].result())
                self.assertNotIn("private", text)
                self.assertNotIn("DEADBEEF", text)

    def test_post_foreground_mismatch_discards_slot_values_and_duration(self) -> None:
        foreground = SyntheticForeground([
            matched(),
            refused(ForegroundGateReason.MISMATCH),
        ])
        coordinator, clock, timer, backend, reader, *_ = self._coordinator(
            foreground=foreground
        )
        self._arm_and_fire(coordinator, clock, timer)
        result = coordinator.result()
        self.assertEqual(
            result.reason,
            ArmedInactiveComboReason.FOREGROUND_POSTCHECK_FAILED,
        )
        self.assertIsNone(result.candidate_a)
        self.assertIsNone(result.candidate_b)
        self.assertIsNone(result.transaction_ms)
        self.assertEqual(len(reader.calls), 41)
        self.assertEqual(backend.close_calls, 1)

    def test_transaction_duration_exact_boundary_and_above_discard(self) -> None:
        exact = self._coordinator(transaction_ms=MAX_TRANSACTION_MS)
        self._arm_and_fire(exact[0], exact[1], exact[2])
        self.assertEqual(exact[0].result().state, ArmedInactiveComboState.COMPLETED)
        self.assertEqual(exact[0].result().transaction_ms, MAX_TRANSACTION_MS)

        over = self._coordinator(transaction_ms=MAX_TRANSACTION_MS + 0.001)
        self._arm_and_fire(over[0], over[1], over[2])
        result = over[0].result()
        self.assertEqual(result.reason, ArmedInactiveComboReason.TRANSACTION_EXPIRED)
        self.assertIsNone(result.candidate_a)
        self.assertIsNone(result.candidate_b)
        self.assertIsNone(result.transaction_ms)
        self.assertEqual(over[3].close_calls, 1)

    def test_result_and_ui_never_expose_private_or_partial_values(self) -> None:
        foreground = SyntheticForeground([refused(ForegroundGateReason.MISMATCH)])
        coordinator, clock, timer, _, _, _, _ = self._coordinator(
            foreground=foreground
        )
        self._arm_and_fire(coordinator, clock, timer)
        result_text = repr(coordinator.result())
        for secret in (
            str(PROCESS_ID), "HWND", "FakeGame.exe", "0x", "handle",
            "address", "SyntheticComboType", "FName", "bytes", "native",
            "DEADBEEF", "-1", "2,",
        ):
            self.assertNotIn(secret, result_text)

        application = QApplication.instance() or QApplication([])
        engine = CombatEngine(
            BuildValidationMemoryService(
                coordinator.session,
                armed_coordinator=coordinator,
            ),
            DisabledInputService(),
        )
        window = MainWindow(engine)
        try:
            window.show(); application.processEvents()
            ui_text = window._armed_inactive_combo_value.text()
            self.assertIn("No values were retained", ui_text)
            for secret in (str(PROCESS_ID), "HWND", "FakeGame.exe", "0x", "DEADBEEF"):
                self.assertNotIn(secret, ui_text)
        finally:
            window.close(); application.processEvents()

    def test_offscreen_ui_lifecycle_states(self) -> None:
        application = QApplication.instance() or QApplication([])
        cases: list[tuple[str, ArmedInactiveComboState]] = []

        ready = self._coordinator(); ready[0].ui_ready()
        cases.append((ready[0].result().state.value, ArmedInactiveComboState.READY))
        countdown = self._coordinator(); countdown[0].ui_ready(); countdown[0].arm()
        cases.append((countdown[0].result().state.value, ArmedInactiveComboState.COUNTDOWN))
        cancelled = self._coordinator(); cancelled[0].ui_ready(); cancelled[0].cancel()
        cases.append((cancelled[0].result().state.value, ArmedInactiveComboState.CANCELLED))
        expired = self._coordinator(); expired[0].ui_ready(); expired[2].fire()
        cases.append((expired[0].result().state.value, ArmedInactiveComboState.EXPIRED))
        completed = self._coordinator(); self._arm_and_fire(completed[0], completed[1], completed[2])
        cases.append((completed[0].result().state.value, ArmedInactiveComboState.COMPLETED))
        rejected = self._coordinator(foreground=SyntheticForeground([
            refused(ForegroundGateReason.NULL_WINDOW)
        ])); self._arm_and_fire(rejected[0], rejected[1], rejected[2])
        cases.append((rejected[0].result().state.value, ArmedInactiveComboState.REFUSED))

        coordinators = (ready, countdown, cancelled, expired, completed, rejected)
        for bundle, (_, expected) in zip(coordinators, cases, strict=True):
            engine = CombatEngine(
                BuildValidationMemoryService(
                    bundle[0].session,
                    armed_coordinator=bundle[0],
                ),
                DisabledInputService(),
            )
            window = MainWindow(engine)
            try:
                window.show(); application.processEvents()
                text = window._armed_inactive_combo_value.text()
                self.assertIn(expected.value, text)
                self.assertEqual(window._arm_button.isEnabled(), expected is ArmedInactiveComboState.READY)
                self.assertEqual(
                    window._cancel_button.isEnabled(),
                    expected in {ArmedInactiveComboState.READY, ArmedInactiveComboState.COUNTDOWN},
                )
            finally:
                window.close(); application.processEvents()

    def test_production_foreground_service_fails_closed_for_all_categories(self) -> None:
        class Api:
            def __init__(self, window: int, pid: int, thread: int = 1, error: Exception | None = None) -> None:
                self.window = window
                self.pid = pid
                self.thread = thread
                self.error = error

            def GetForegroundWindow(self) -> int:
                if self.error is not None:
                    raise self.error
                return self.window

            def GetWindowThreadProcessId(self, _: object, pointer: object) -> int:
                if self.error is not None:
                    raise self.error
                ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD)).contents.value = self.pid
                return self.thread

        cases = (
            (Api(0, PROCESS_ID), ForegroundGateReason.NULL_WINDOW),
            (Api(1, 0), ForegroundGateReason.ZERO_PROCESS),
            (Api(1, PROCESS_ID + 1), ForegroundGateReason.MISMATCH),
            (Api(1, PROCESS_ID, thread=0), ForegroundGateReason.API_FAILURE),
            (Api(1, PROCESS_ID, error=OSError("private native error")), ForegroundGateReason.API_FAILURE),
            (Api(1, PROCESS_ID, error=RuntimeError("private exception")), ForegroundGateReason.UNEXPECTED_FAILURE),
        )
        for api, reason in cases:
            with self.subTest(reason=reason):
                result = WindowsForegroundIdentityService(
                    platform="win32", api=api
                ).check(PROCESS_ID)
                self.assertFalse(result.matched)
                self.assertEqual(result.reason, reason)
        self.assertTrue(
            WindowsForegroundIdentityService(
                platform="win32", api=Api(1, PROCESS_ID)
            ).check(PROCESS_ID).matched
        )
        self.assertEqual(
            WindowsForegroundIdentityService(platform="linux").check(PROCESS_ID).reason,
            ForegroundGateReason.UNSUPPORTED_OS,
        )

    def test_source_has_one_single_shot_timer_and_no_thread_poll_retry_or_reattach(self) -> None:
        source = (
            Path("src/dragonsword_accessibility/services/armed_inactive_combo.py")
            .read_text(encoding="utf-8")
            + Path("src/dragonsword_accessibility/services/qt_timer.py")
            .read_text(encoding="utf-8")
        ).lower()
        self.assertNotIn("qthread", source)
        self.assertNotIn("threading", source)
        self.assertNotIn("starttimer", source)
        self.assertNotIn("reattach", source)
        self.assertNotIn("polling", source)
        self.assertNotIn("retry", source)
        self.assertIn("setsingleshot(true)", source)

    def test_production_qt_timer_is_single_shot_and_precise(self) -> None:
        QApplication.instance() or QApplication([])
        timer = QtSingleShotTimer(lambda: None)
        self.assertTrue(timer.is_single_shot)
        self.assertEqual(timer._timer.timerType(), Qt.TimerType.PreciseTimer)


if __name__ == "__main__":
    unittest.main()
