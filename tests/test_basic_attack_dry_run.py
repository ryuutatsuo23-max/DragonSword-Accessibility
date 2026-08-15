from __future__ import annotations

import ast
from contextlib import redirect_stderr
from dataclasses import replace
import io
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import (
    _TargetLockMonitorApplicationResources,
    parse_args,
)
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.active_slot import ActiveSlotObservationProfile
from dragonsword_accessibility.memory.build_validation import BuildProfile
from dragonsword_accessibility.memory.target_lock import TargetObservationProfile
from dragonsword_accessibility.models import (
    AutomationState,
    BasicAttackDecisionReason,
    BasicAttackDryRunPolicy,
    GlobalHotkeyRegistrationState,
    TargetLockFact,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
)
from dragonsword_accessibility.services.basic_attack_dry_run import (
    APPROVED_BASIC_ATTACK_DRY_RUN_POLICY,
    GlobalBasicAttackDryRunHotkeyController,
    VK_F8,
    VK_F9,
    VK_F10,
    _Command,
    _HOTKEY_ID_F8,
    _HOTKEY_ID_F9,
    _HOTKEY_ID_F10,
)
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.services.observation_lease import (
    ObservationLeaseCoordinator,
    _AcquisitionOutcome,
    _AcquisitionResult,
    _ReleaseOutcome,
    _ReleaseResult,
)
from dragonsword_accessibility.ui.main_window import MainWindow


REQUIRED = [
    "--dry-run-basic-attack",
    "--build-profile",
    "build.json",
    "--verify-read-path",
    "--observation-profile",
    "active.json",
    "--target-observation-profile",
    "target.json",
]


class Clock:
    def __init__(self, now_ns: int = 1_000_000_000) -> None:
        self.now_ns = now_ns

    def __call__(self) -> int:
        return self.now_ns


class FakeNativeApplication:
    def __init__(self) -> None:
        self.installed: list[object] = []
        self.removed: list[object] = []

    def thread(self) -> object:
        return QThread.currentThread()

    def installNativeEventFilter(self, event_filter: object) -> None:
        self.installed.append(event_filter)

    def removeNativeEventFilter(self, event_filter: object) -> None:
        self.removed.append(event_filter)


class FakeRegistrar:
    def __init__(self) -> None:
        self.supported = True
        self.register_calls: list[tuple[int, int]] = []
        self.unregister_calls: list[int] = []
        self.fail_register_at: int | None = None

    def register(self, hotkey_id: int, virtual_key: int) -> bool:
        self.register_calls.append((hotkey_id, virtual_key))
        return self.fail_register_at != len(self.register_calls)

    def unregister(self, hotkey_id: int) -> bool:
        self.unregister_calls.append(hotkey_id)
        return True


def monitor_status(
    state: TargetLockMonitorState,
    reason: TargetLockMonitorReason,
    fact_state: TargetLockFactState | None = None,
    *,
    cleanup_pending: bool = False,
) -> TargetLockMonitorStatus:
    return TargetLockMonitorStatus(state, reason, fact_state, cleanup_pending)


def target_fact(
    state: TargetLockFactState,
    now_ns: int,
    *,
    session_generation: int = 7,
    monitor_generation: int = 1,
    transaction_generation: int = 1,
) -> TargetLockFact:
    return TargetLockFact(
        state,
        now_ns,
        session_generation,
        monitor_generation,
        transaction_generation,
        now_ns,
    )


def publish_fact(engine: CombatEngine, clock: Clock, state: TargetLockFactState) -> bool:
    reason = (
        TargetLockMonitorReason.TARGET_PRESENT
        if state is TargetLockFactState.PRESENT
        else TargetLockMonitorReason.TARGET_ABSENT
    )
    return engine.update_dry_run_target_lock(
        monitor_status(TargetLockMonitorState.WAITING, reason, state),
        target_fact(state, clock.now_ns, transaction_generation=clock.now_ns),
    )


def make_engine(
    *,
    maximum_proposals: int = 120,
) -> tuple[CombatEngine, Clock, GlobalBasicAttackDryRunHotkeyController, FakeRegistrar]:
    QApplication.instance() or QApplication([])
    clock = Clock()
    policy = replace(
        APPROVED_BASIC_ATTACK_DRY_RUN_POLICY,
        maximum_proposal_count=maximum_proposals,
    )
    engine = CombatEngine(
        memory_service=BuildValidationMemoryService(),
        input_service=DisabledInputService(),
        dry_run_policy=policy,
        dry_run_clock=clock,
    )
    registrar = FakeRegistrar()
    controller = GlobalBasicAttackDryRunHotkeyController(
        application=FakeNativeApplication(),
        engine=engine,
        registrar=registrar,
        request_emergency_cleanup=lambda: None,
        request_quit_cleanup=lambda: None,
    )
    engine.attach_dry_run_hotkeys(controller)
    engine.dry_run_ui_ready()
    publish_fact(engine, clock, TargetLockFactState.ABSENT)
    return engine, clock, controller, registrar


class PolicyAndCliTests(unittest.TestCase):
    def test_approved_policy_is_exact_conservative_and_immutable(self) -> None:
        policy = APPROVED_BASIC_ATTACK_DRY_RUN_POLICY
        self.assertEqual(policy.decision_interval_ns, 1_000_000_000)
        self.assertEqual(policy.decision_policy.target_maximum_age_ns, 250_000_000)
        self.assertEqual(policy.decision_policy.foreground_maximum_age_ns, 250_000_000)
        self.assertEqual(policy.decision_policy.proposal_maximum_age_ns, 100_000_000)
        self.assertEqual(policy.maximum_proposal_count, 120)
        with self.assertRaises(Exception):
            policy.maximum_proposal_count = 121  # type: ignore[misc]

    def test_cli_requires_exact_monitor_prerequisites_and_excludes_every_mode(self) -> None:
        args = parse_args(REQUIRED)
        self.assertTrue(args.dry_run_basic_attack)
        self.assertFalse(parse_args([]).dry_run_basic_attack)
        for option in (
            "--build-profile",
            "--verify-read-path",
            "--observation-profile",
            "--target-observation-profile",
        ):
            values = list(REQUIRED)
            index = values.index(option)
            del values[index:index + (1 if option == "--verify-read-path" else 2)]
            with self.subTest(missing=option), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(values)
        conflicts = (
            ["--monitor-target-lock"],
            ["--measure-target-lock-timing-once", "--timing-target-state", "absent"],
            ["--observe-active-slot"],
            ["--observe-target-lock"],
            ["--verify-active-combo-component"],
            ["--observe-combo-signal-candidates"],
            ["--observe-inactive-combo-signal-candidates"],
            ["--arm-inactive-combo-signal-candidates"],
            ["--global-observation-hotkey"],
            ["--match-combo-correlation"],
            ["--smoke-test"],
        )
        for conflict in conflicts:
            with self.subTest(conflict=conflict), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(REQUIRED + conflict)

    def test_plain_import_does_not_load_dry_run_or_monitor_runtime(self) -> None:
        command = (
            "import sys; import dragonsword_accessibility.app; "
            "assert 'dragonsword_accessibility.services.basic_attack_dry_run' not in sys.modules; "
            "assert 'dragonsword_accessibility.services.target_lock_monitor_runtime' not in sys.modules"
        )
        environment = dict(os.environ)
        environment.update(
            {
                "PYTHONPATH": str(Path("src").resolve()),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        completed = subprocess.run(
            [sys.executable, "-c", command],
            cwd=Path.cwd(),
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)


class EngineDryRunTests(unittest.TestCase):
    def test_f8_generations_absent_state_and_disable_are_authoritative(self) -> None:
        engine, clock, _, _ = make_engine()
        try:
            self.assertIs(engine.dry_run_status().automation, AutomationState.DISABLED)
            self.assertTrue(engine.request_automation_toggle())
            enabled_generation = engine._dry_run_automation_generation
            self.assertIs(engine.dry_run_status().automation, AutomationState.ENABLED)
            clock.now_ns += 2_000_000_000
            publish_fact(engine, clock, TargetLockFactState.ABSENT)
            self.assertEqual(engine.dry_run_status().proposal_count, 0)
            self.assertIs(
                engine.dry_run_status().decision_reason,
                BasicAttackDecisionReason.TARGET_ABSENT,
            )
            self.assertTrue(engine.request_automation_toggle())
            self.assertGreater(engine._dry_run_automation_generation, enabled_generation)
            self.assertIs(engine.dry_run_status().automation, AutomationState.DISABLED)
            self.assertFalse(engine.dry_run_status().proposal_available)
        finally:
            engine.shutdown()

    def test_proposal_requires_fresh_present_foreground_and_due_without_replay(self) -> None:
        engine, clock, _, _ = make_engine()
        try:
            self.assertTrue(engine.request_automation_toggle())
            clock.now_ns += 100_000_000
            publish_fact(engine, clock, TargetLockFactState.PRESENT)
            self.assertEqual(engine.dry_run_status().proposal_count, 0)
            clock.now_ns += 1_000_000_000
            publish_fact(engine, clock, TargetLockFactState.PRESENT)
            self.assertEqual(engine.dry_run_status().proposal_count, 1)
            self.assertTrue(engine.dry_run_status().proposal_available)

            clock.now_ns += 1
            engine.update_dry_run_target_lock(
                monitor_status(TargetLockMonitorState.READING, TargetLockMonitorReason.READING),
                None,
            )
            self.assertFalse(engine.dry_run_status().proposal_available)
            self.assertEqual(engine.dry_run_status().proposal_count, 1)
            clock.now_ns += 100_000_000
            publish_fact(engine, clock, TargetLockFactState.PRESENT)
            self.assertEqual(engine.dry_run_status().proposal_count, 1)

            engine.update_dry_run_target_lock(
                monitor_status(
                    TargetLockMonitorState.WAITING,
                    TargetLockMonitorReason.FOREGROUND_MISMATCH,
                ),
                None,
            )
            self.assertFalse(engine.dry_run_status().proposal_available)
            self.assertIs(
                engine.dry_run_status().decision_reason,
                BasicAttackDecisionReason.FOREGROUND_MISMATCH,
            )
            clock.now_ns += 1
            publish_fact(engine, clock, TargetLockFactState.PRESENT)
            self.assertEqual(engine.dry_run_status().proposal_count, 1)
            clock.now_ns += 1_000_000_000
            publish_fact(engine, clock, TargetLockFactState.PRESENT)
            self.assertEqual(engine.dry_run_status().proposal_count, 2)
        finally:
            engine.shutdown()

    def test_dense_monitor_publications_cannot_shorten_one_second_cadence(self) -> None:
        engine, clock, _, _ = make_engine()
        try:
            self.assertTrue(engine.request_automation_toggle())
            publish_fact(engine, clock, TargetLockFactState.PRESENT)
            for _ in range(33):
                engine.update_dry_run_target_lock(
                    monitor_status(
                        TargetLockMonitorState.READING,
                        TargetLockMonitorReason.READING,
                    ),
                    None,
                )
                clock.now_ns += 100_000_000
                publish_fact(engine, clock, TargetLockFactState.PRESENT)
                engine.dry_run_status()
                engine.dry_run_status()
            self.assertEqual(engine.dry_run_status().proposal_count, 3)
        finally:
            engine.shutdown()

    def test_stale_malformed_session_change_and_emergency_fail_closed(self) -> None:
        engine, clock, _, _ = make_engine()
        try:
            engine.request_automation_toggle()
            stale = target_fact(TargetLockFactState.PRESENT, clock.now_ns - 250_000_001)
            self.assertTrue(
                engine.update_dry_run_target_lock(
                    monitor_status(
                        TargetLockMonitorState.WAITING,
                        TargetLockMonitorReason.TARGET_PRESENT,
                        TargetLockFactState.PRESENT,
                    ),
                    stale,
                )
            )
            self.assertIs(
                engine.dry_run_status().decision_reason,
                BasicAttackDecisionReason.TARGET_STALE,
            )
            changed = target_fact(
                TargetLockFactState.PRESENT,
                clock.now_ns,
                session_generation=8,
            )
            self.assertFalse(
                engine.update_dry_run_target_lock(
                    monitor_status(
                        TargetLockMonitorState.WAITING,
                        TargetLockMonitorReason.TARGET_PRESENT,
                        TargetLockFactState.PRESENT,
                    ),
                    changed,
                )
            )
            self.assertFalse(engine.dry_run_status().proposal_available)
            self.assertIs(engine.dry_run_status().automation, AutomationState.DISABLED)
            engine.emergency_stop()
            self.assertIs(
                engine.dry_run_status().decision_reason,
                BasicAttackDecisionReason.EMERGENCY_STOPPED,
            )
        finally:
            engine.shutdown()

    def test_proposal_count_ceiling_is_terminal_for_launch(self) -> None:
        engine, clock, _, _ = make_engine(maximum_proposals=2)
        try:
            engine.request_automation_toggle()
            publish_fact(engine, clock, TargetLockFactState.PRESENT)
            for expected in (1, 2):
                clock.now_ns += 1_000_000_000
                publish_fact(engine, clock, TargetLockFactState.PRESENT)
                self.assertEqual(engine.dry_run_status().proposal_count, expected)
            clock.now_ns += 1_000_000_000
            publish_fact(engine, clock, TargetLockFactState.PRESENT)
            status = engine.dry_run_status()
            self.assertEqual(status.proposal_count, 2)
            self.assertFalse(status.proposal_available)
            self.assertIs(status.automation, AutomationState.DISABLED)
            self.assertIs(
                status.decision_reason,
                BasicAttackDecisionReason.PROPOSAL_LIMIT_REACHED,
            )
            self.assertFalse(engine.request_automation_toggle())
        finally:
            engine.shutdown()

    def test_disabled_input_is_exact_empty_and_send_is_never_called(self) -> None:
        with patch.object(
            DisabledInputService,
            "send",
            side_effect=AssertionError("send must never be called"),
        ) as send:
            engine, clock, _, _ = make_engine()
            try:
                engine.request_automation_toggle()
                publish_fact(engine, clock, TargetLockFactState.PRESENT)
                clock.now_ns += 1_000_000_000
                publish_fact(engine, clock, TargetLockFactState.PRESENT)
                snapshot = engine.snapshot()
                self.assertFalse(snapshot.input_available)
                self.assertEqual(snapshot.allowed_inputs, ())
                send.assert_not_called()
            finally:
                engine.shutdown()


class GlobalControlTests(unittest.TestCase):
    def test_registration_and_cleanup_order_are_exact_and_f7_is_absent(self) -> None:
        engine, _, controller, registrar = make_engine()
        try:
            self.assertEqual(
                registrar.register_calls,
                [
                    (_HOTKEY_ID_F9, VK_F9),
                    (_HOTKEY_ID_F10, VK_F10),
                    (_HOTKEY_ID_F8, VK_F8),
                ],
            )
            self.assertNotIn(0x76, [key for _, key in registrar.register_calls])
            self.assertTrue(controller.cleanup())
            self.assertEqual(
                registrar.unregister_calls,
                [_HOTKEY_ID_F8, _HOTKEY_ID_F10, _HOTKEY_ID_F9],
            )
        finally:
            engine.shutdown()

    def test_partial_registration_rolls_back_and_refuses_engine(self) -> None:
        QApplication.instance() or QApplication([])
        clock = Clock()
        engine = CombatEngine(
            BuildValidationMemoryService(),
            DisabledInputService(),
            dry_run_policy=APPROVED_BASIC_ATTACK_DRY_RUN_POLICY,
            dry_run_clock=clock,
        )
        registrar = FakeRegistrar()
        registrar.fail_register_at = 3
        quits: list[str] = []
        controller = GlobalBasicAttackDryRunHotkeyController(
            application=FakeNativeApplication(),
            engine=engine,
            registrar=registrar,
            request_emergency_cleanup=lambda: None,
            request_quit_cleanup=lambda: quits.append("quit"),
        )
        engine.attach_dry_run_hotkeys(controller)
        engine.dry_run_ui_ready()
        publish_fact(engine, clock, TargetLockFactState.ABSENT)
        self.assertEqual(
            registrar.unregister_calls,
            [_HOTKEY_ID_F10, _HOTKEY_ID_F9],
        )
        self.assertIs(
            controller.result().registration,
            GlobalHotkeyRegistrationState.REFUSED,
        )
        self.assertEqual(quits, ["quit"])
        self.assertIs(engine.dry_run_status().automation, AutomationState.UNAVAILABLE)
        engine.shutdown()

    def test_f8_f9_and_f10_dispatch_only_authoritative_requests(self) -> None:
        emergency: list[str] = []
        quits: list[str] = []
        engine, _, controller, _ = make_engine()
        controller._request_emergency_cleanup = lambda: emergency.append("F9")
        controller._request_quit_cleanup = lambda: quits.append("F10")
        generation = controller._generation
        controller._dispatch(generation, _Command.TOGGLE)
        self.assertIs(engine.dry_run_status().automation, AutomationState.ENABLED)
        controller._dispatch(generation, _Command.EMERGENCY_STOP)
        self.assertEqual(emergency, ["F9"])
        self.assertFalse(engine.dry_run_status().proposal_available)

        engine2, _, controller2, _ = make_engine()
        controller2._request_quit_cleanup = lambda: quits.append("F10")
        generation2 = controller2._generation
        controller2._dispatch(generation2, _Command.QUIT)
        self.assertEqual(quits, ["F10"])
        self.assertIs(
            engine2.dry_run_status().decision_reason,
            BasicAttackDecisionReason.SHUTDOWN,
        )
        engine.shutdown()
        engine2.shutdown()


class PresentationAndIsolationTests(unittest.TestCase):
    def test_ui_is_current_only_sanitized_and_prominent(self) -> None:
        QApplication.instance() or QApplication([])
        engine = CombatEngine(
            BuildValidationMemoryService(),
            DisabledInputService(),
            dry_run_policy=APPROVED_BASIC_ATTACK_DRY_RUN_POLICY,
        )
        window = MainWindow(
            engine,
            shutdown_on_close=False,
            shutdown_callback=lambda: None,
            emergency_stop_callback=lambda: None,
            target_lock_monitoring=True,
            dry_run_basic_attack=True,
            quit_callback=lambda: None,
        )
        try:
            self.assertEqual(window._dry_run_banner.text(), "DRY RUN — NO GAME INPUT")
            self.assertEqual(window._dry_run_count_value.text(), "0 / 120")
            self.assertNotIn("F7", window._global_hotkey_value.text())
            self.assertIn("F8", window._global_hotkey_value.text())
            rendered = " ".join(
                (
                    window._dry_run_decision_value.text(),
                    window._dry_run_count_value.text(),
                    window._dry_run_proposal_value.text(),
                )
            ).lower()
            for forbidden in (
                "timestamp",
                "address",
                "pointer",
                "pid",
                "identity",
                "history",
            ):
                self.assertNotIn(forbidden, rendered)
        finally:
            window.close()
            engine.shutdown()

    def test_direct_wiring_and_forbidden_surfaces_are_absent(self) -> None:
        root = Path("src/dragonsword_accessibility")
        engine_source = (root / "engine.py").read_text(encoding="utf-8")
        app_source = (root / "app.py").read_text(encoding="utf-8")
        dry_source = (root / "services/basic_attack_dry_run.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("self.decide_basic_attack(context)", engine_source)
        self.assertIn("update_dry_run_target_lock(status, fact)", app_source)
        self.assertNotIn("getattr(", dry_source)
        self.assertNotIn("importlib", dry_source)
        for forbidden in (
            "SendInput",
            "WriteProcessMemory",
            "PostMessage",
            "SendMessage",
            "SetWindowsHookEx",
            "GetAsyncKeyState",
            "screenshot",
            "capture",
            "OCR",
            "pydirectinput",
            "keyboard",
            "inject",
            "retry",
            "poll",
            "open(",
            "write_text",
            "write_bytes",
        ):
            self.assertNotIn(forbidden, dry_source)
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            sends = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "send"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "_input_service"
            ]
            if path.name == "engine.py":
                self.assertEqual(len(sends), 1, path)
            else:
                self.assertEqual(sends, [], path)


class SyncLeaseBackend:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def request_acquire(self, generation: int, callback: object) -> bool:
        self.events.append("lease acquire")
        return callback(_AcquisitionResult(generation, _AcquisitionOutcome.ACQUIRED)) is True  # type: ignore[operator]

    def request_release(self, generation: int, callback: object) -> bool:
        self.events.append("lease release")
        return callback(_ReleaseResult(generation, _ReleaseOutcome.RELEASED)) is True  # type: ignore[operator]


class RecordingLease(ObservationLeaseCoordinator):
    def __init__(self, events: list[str], **kwargs: object) -> None:
        self.events = events
        super().__init__(**kwargs)

    def stop(self) -> bool:
        self.events.append("lease stop")
        return super().stop()

    def owner_cleanup_complete(self, generation: int, succeeded: bool) -> bool:
        self.events.append("owner acknowledge")
        return super().owner_cleanup_complete(generation, succeeded)


class FakeOwnerApplication:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def quit(self) -> None:
        self.events.append("quit")


class FactPublishingMonitor:
    def __init__(self, sink: object, events: list[str], clock: Clock) -> None:
        self.sink = sink
        self.events = events
        self.clock = clock
        self.session_generation = 0

    def start(self, *, session_generation: int) -> bool:
        self.session_generation = session_generation
        self.events.append("monitor start")
        fact = target_fact(
            TargetLockFactState.ABSENT,
            self.clock.now_ns,
            session_generation=session_generation,
        )
        self.sink(  # type: ignore[operator]
            monitor_status(
                TargetLockMonitorState.WAITING,
                TargetLockMonitorReason.TARGET_ABSENT,
                TargetLockFactState.ABSENT,
            ),
            fact,
        )
        return True

    def stop(self, reason: TargetLockMonitorReason) -> bool:
        self.events.append("monitor stop")
        self.sink(  # type: ignore[operator]
            monitor_status(
                TargetLockMonitorState.STOPPING,
                reason,
                cleanup_pending=True,
            ),
            None,
        )
        self.sink(  # type: ignore[operator]
            monitor_status(TargetLockMonitorState.STOPPED, reason),
            None,
        )
        return True

    def current_fact(self) -> None:
        return None


def synthetic_profiles() -> tuple[BuildProfile, ActiveSlotObservationProfile, TargetObservationProfile]:
    build = BuildProfile(1, "Synthetic", "Fake.exe", "Fake.exe", 1, "a" * 64)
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


class OwnerCleanupTests(unittest.TestCase):
    def test_f9_and_f10_cleanup_release_hotkeys_engine_worker_owner_and_lease(self) -> None:
        QApplication.instance() or QApplication([])
        build, active, target = synthetic_profiles()
        for command, expected_reason in (
            (_Command.EMERGENCY_STOP, BasicAttackDecisionReason.EMERGENCY_STOPPED),
            (_Command.QUIT, BasicAttackDecisionReason.SHUTDOWN),
        ):
            with self.subTest(command=command):
                events: list[str] = []
                clock = Clock()
                engine = CombatEngine(
                    BuildValidationMemoryService(),
                    DisabledInputService(),
                    dry_run_policy=APPROVED_BASIC_ATTACK_DRY_RUN_POLICY,
                    dry_run_clock=clock,
                )
                registrar = FakeRegistrar()
                application = FakeOwnerApplication(events)
                native_application = FakeNativeApplication()
                args = parse_args(REQUIRED)
                with (
                    patch.object(BuildProfile, "load", return_value=build),
                    patch.object(ActiveSlotObservationProfile, "load", return_value=active),
                    patch.object(TargetObservationProfile, "load", return_value=target),
                ):
                    resources = _TargetLockMonitorApplicationResources(
                        application,  # type: ignore[arg-type]
                        args,
                        lease_backend_factory=lambda: SyncLeaseBackend(events),
                        lease_coordinator_factory=lambda **kwargs: RecordingLease(events, **kwargs),
                        monitor_factory=lambda owner, _metadata, _app, _deps: FactPublishingMonitor(
                            owner.monitor_status_changed, events, clock
                        ),
                        monitor_dependencies={
                            "hotkey_registrar": registrar,
                            "native_event_application": native_application,
                        },
                        dry_run_engine=engine,
                    )
                engine.dry_run_ui_ready()
                self.assertTrue(resources.start())
                self.assertTrue(engine.request_automation_toggle())
                controller = engine._dry_run_hotkeys
                assert controller is not None
                controller._dispatch(controller._generation, command)
                self.assertEqual(
                    registrar.unregister_calls,
                    [_HOTKEY_ID_F8, _HOTKEY_ID_F10, _HOTKEY_ID_F9],
                )
                self.assertLess(
                    events.index("monitor stop"), events.index("owner acknowledge")
                )
                self.assertLess(
                    events.index("owner acknowledge"), events.index("lease release")
                )
                self.assertLess(events.index("lease release"), events.index("quit"))
                self.assertTrue(resources.shutdown())
                self.assertFalse(engine.dry_run_status().proposal_available)
                self.assertIs(engine.dry_run_status().decision_reason, expected_reason)


if __name__ == "__main__":
    unittest.main()
