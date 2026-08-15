from __future__ import annotations

import ast
from collections.abc import Callable
from contextlib import redirect_stderr
import io
from pathlib import Path
import tempfile
from threading import Barrier, Thread
import unittest
from unittest.mock import patch

from PySide6.QtCore import QThread
from PySide6.QtGui import QShortcut
from PySide6.QtWidgets import QApplication, QLabel

from dragonsword_accessibility.app import ApplicationShell, parse_args
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    ExecutableIdentity,
)
from dragonsword_accessibility.models import (
    BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS,
    BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS,
    BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS,
    BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING,
    AutomationState,
    BasicAttackAssistPolicy,
    BasicAttackDecisionReason,
    BasicAttackPolicy,
    CombatAction,
    TargetLockFact,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
)
from dragonsword_accessibility.services.basic_attack_dry_run import (
    APPROVED_BASIC_ATTACK_ASSIST_POLICY,
    GlobalBasicAttackDryRunHotkeyController,
    _Command,
    _HOTKEY_ID_F8,
    _HOTKEY_ID_F9,
    _HOTKEY_ID_F10,
    VK_F8,
    VK_F9,
    VK_F10,
)
from dragonsword_accessibility.services.input import (
    ActionBindingPreset,
    ControlledBasicAttackInputService,
    KeyboardLayout,
    PhysicalInputKind,
)
from dragonsword_accessibility.services.configuration import ConfigurationService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.services.windows_coordination import (
    ForegroundCheckResult,
    ForegroundCheckStatus,
)
from dragonsword_accessibility.models import ForegroundGateReason
from dragonsword_accessibility.ui.main_window import MainWindow


ASSIST_REQUIRED = [
    "--basic-attack-assist",
    "--keyboard-layout",
    "qwerty",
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


class Sender:
    def __init__(self, clock: Clock, delivered: int = 2) -> None:
        self.clock = clock
        self.delivered = delivered
        self.click_calls = 0
        self.release_calls = 0
        self.button_events: list[str] = []
        self.reentrant: Callable[[], None] | None = None

    def supported(self) -> bool:
        return True

    def send_left_click(self) -> int:
        self.click_calls += 1
        self.button_events.append("down")
        self.clock.now_ns += 35_000_000
        callback = self.reentrant
        if callback is not None:
            callback()
        if self.delivered == 2:
            self.button_events.append("up")
        return self.delivered

    def release_left_button(self) -> int:
        self.release_calls += 1
        self.button_events.append("up")
        return 1


class Locator:
    def __init__(self, values: list[ExecutableIdentity] | None = None) -> None:
        self.values = values or [identity()]
        self.calls = 0

    def locate(self, _process_name: str, _module_name: str) -> ExecutableIdentity:
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        return value


class Foreground:
    def __init__(
        self,
        matched: bool = True,
        *,
        clock: Clock | None = None,
        advance_ns: int = 0,
    ) -> None:
        self.matched = matched
        self.clock = clock
        self.advance_ns = advance_ns
        self.calls = 0

    def check(self, _process_id: int) -> ForegroundCheckResult:
        self.calls += 1
        if self.clock is not None:
            self.clock.now_ns += self.advance_ns
        return ForegroundCheckResult(
            ForegroundCheckStatus.MATCHED if self.matched else ForegroundCheckStatus.REFUSED,
            ForegroundGateReason.MATCHED if self.matched else ForegroundGateReason.MISMATCH,
        )


class NativeApplication:
    def thread(self) -> object:
        return QThread.currentThread()

    def installNativeEventFilter(self, _event_filter: object) -> None:
        return None

    def removeNativeEventFilter(self, _event_filter: object) -> None:
        return None


class Registrar:
    supported = True

    def __init__(self) -> None:
        self.registered: list[tuple[int, int]] = []
        self.unregistered: list[int] = []

    def register(self, hotkey_id: int, virtual_key: int) -> bool:
        self.registered.append((hotkey_id, virtual_key))
        return True

    def unregister(self, hotkey_id: int) -> bool:
        self.unregistered.append(hotkey_id)
        return True


def profile() -> BuildProfile:
    return BuildProfile(
        1,
        "Synthetic exact build",
        "DragonSword.exe",
        "DragonSword.exe",
        100,
        "0" * 64,
    )


def identity(process_id: int = 42, creation_time: int = 9) -> ExecutableIdentity:
    return ExecutableIdentity(
        process_id,
        "DragonSword.exe",
        "DragonSword.exe",
        Path("C:/Synthetic/DragonSword.exe"),
        creation_time,
        0x100000,
    )


def monitor_status(state: TargetLockFactState) -> TargetLockMonitorStatus:
    return TargetLockMonitorStatus(
        TargetLockMonitorState.WAITING,
        (
            TargetLockMonitorReason.TARGET_PRESENT
            if state is TargetLockFactState.PRESENT
            else TargetLockMonitorReason.TARGET_ABSENT
        ),
        state,
        False,
    )


def target_fact(
    state: TargetLockFactState,
    now_ns: int,
    transaction: int,
    *,
    session: int = 7,
    monitor: int = 1,
) -> TargetLockFact:
    return TargetLockFact(state, now_ns, session, monitor, transaction, now_ns)


def policy(
    *,
    interval_ms: int = 500,
    maximum_actions: int = 240,
    maximum_duration_ns: int = 120_000_000_000,
) -> BasicAttackAssistPolicy:
    return BasicAttackAssistPolicy(
        BasicAttackPolicy(True, 2, 250_000_000, 250_000_000, 100_000_000),
        interval_ms * 1_000_000,
        maximum_actions,
        maximum_duration_ns,
    )


def make_engine(
    *,
    selected_policy: BasicAttackAssistPolicy | None = None,
    sender: Sender | None = None,
    locator: Locator | None = None,
    foreground: Foreground | None = None,
) -> tuple[
    CombatEngine,
    Clock,
    Sender,
    Foreground,
    GlobalBasicAttackDryRunHotkeyController,
    Registrar,
]:
    QApplication.instance() or QApplication([])
    clock = sender.clock if sender is not None else Clock()
    selected_sender = sender or Sender(clock)
    selected_locator = locator or Locator()
    selected_foreground = foreground or Foreground()
    service = ControlledBasicAttackInputService(
        ActionBindingPreset(KeyboardLayout.QWERTY),
        sender=selected_sender,
        clock=clock,
        one_action_limit=False,
    )
    service.configure_target(profile(), selected_locator, selected_foreground)
    engine = CombatEngine(
        BuildValidationMemoryService(),
        service,
        basic_attack_assist_policy=selected_policy or policy(),
        dry_run_clock=clock,
    )
    registrar = Registrar()
    controller = GlobalBasicAttackDryRunHotkeyController(
        application=NativeApplication(),
        engine=engine,
        registrar=registrar,
        request_emergency_cleanup=lambda: None,
        request_quit_cleanup=lambda: None,
    )
    engine.attach_dry_run_hotkeys(controller)
    engine.dry_run_ui_ready()
    engine.update_dry_run_target_lock(
        monitor_status(TargetLockFactState.ABSENT),
        target_fact(TargetLockFactState.ABSENT, clock.now_ns, 1),
    )
    return engine, clock, selected_sender, selected_foreground, controller, registrar


def publish(
    engine: CombatEngine,
    clock: Clock,
    state: TargetLockFactState,
    transaction: int,
) -> bool:
    return engine.update_dry_run_target_lock(
        monitor_status(state),
        target_fact(state, clock.now_ns, transaction),
    )


class PolicyAndCliTests(unittest.TestCase):
    def test_approved_policy_is_exact_conservative_immutable_and_accepted(self) -> None:
        selected = APPROVED_BASIC_ATTACK_ASSIST_POLICY
        self.assertTrue(selected.decision_policy.accepted)
        self.assertEqual(selected.action_interval_ns, 500_000_000)
        self.assertEqual(selected.maximum_action_count, 240)
        self.assertEqual(selected.maximum_enabled_duration_ns, 120_000_000_000)
        self.assertEqual(selected.decision_policy.target_maximum_age_ns, 250_000_000)
        self.assertEqual(selected.decision_policy.foreground_maximum_age_ns, 250_000_000)
        self.assertEqual(selected.decision_policy.proposal_maximum_age_ns, 100_000_000)
        with self.assertRaises(Exception):
            selected.maximum_action_count = 241  # type: ignore[misc]

    def test_action_limit_cli_default_range_and_strict_rejections(self) -> None:
        self.assertEqual(parse_args(ASSIST_REQUIRED).basic_attack_max_actions, 240)
        for value in range(1, 241):
            with self.subTest(value=value):
                args = parse_args(
                    ASSIST_REQUIRED
                    + ["--basic-attack-max-actions", str(value)]
                )
                self.assertEqual(args.basic_attack_max_actions, value)

        malformed = (
            "0",
            "-1",
            "True",
            "false",
            "1.0",
            "+1",
            "01",
            " 1",
            "1 ",
            "241",
            str(2**128),
        )
        for value in malformed:
            with self.subTest(value=value), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(
                        ASSIST_REQUIRED
                        + ["--basic-attack-max-actions", value]
                    )

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["--basic-attack-max-actions", "5"])
        for duplicate in (
            ["--basic-attack-max-actions", "5", "--basic-attack-max-actions", "5"],
            ["--basic-attack-max-actions=5", "--basic-attack-max-actions=4"],
        ):
            with self.subTest(duplicate=duplicate), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(ASSIST_REQUIRED + duplicate)

    def test_action_limit_policy_rejects_non_strict_or_above_ceiling_values(self) -> None:
        base = APPROVED_BASIC_ATTACK_ASSIST_POLICY
        for value in (True, "5", 0, -1, 241, 2**128):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                BasicAttackAssistPolicy(
                    base.decision_policy,
                    base.action_interval_ns,
                    value,  # type: ignore[arg-type]
                    base.maximum_enabled_duration_ns,
                )

    def test_interval_cli_default_range_and_strict_rejections(self) -> None:
        args = parse_args(ASSIST_REQUIRED)
        self.assertEqual(
            args.basic_attack_interval_ms,
            BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS,
        )
        for value in (
            BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS,
            400,
            BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS,
            BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS,
        ):
            with self.subTest(value=value):
                parsed = parse_args(
                    ASSIST_REQUIRED + ["--basic-attack-interval-ms", str(value)]
                )
                self.assertEqual(parsed.basic_attack_interval_ms, value)

        malformed = (
            "0",
            "-1",
            "True",
            "false",
            "1.0",
            "+250",
            "0250",
            " 250",
            "250 ",
            "249",
            "1001",
            str(2**128),
        )
        for value in malformed:
            with self.subTest(value=value), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(
                        ASSIST_REQUIRED + ["--basic-attack-interval-ms", value]
                    )

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["--basic-attack-interval-ms", "500"])
        for duplicate in (
            ["--basic-attack-interval-ms", "500", "--basic-attack-interval-ms", "500"],
            ["--basic-attack-interval-ms=400", "--basic-attack-interval-ms=350"],
        ):
            with self.subTest(duplicate=duplicate), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(ASSIST_REQUIRED + duplicate)

        base = APPROVED_BASIC_ATTACK_ASSIST_POLICY
        for value in (
            True,
            "500000000",
            0,
            -1,
            249_000_000,
            1_001_000_000,
            500_000_001,
            2**128,
        ):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                BasicAttackAssistPolicy(
                    base.decision_policy,
                    value,  # type: ignore[arg-type]
                    base.maximum_action_count,
                    base.maximum_enabled_duration_ns,
                )

    def test_cli_requires_exact_prerequisites_and_excludes_every_other_mode(self) -> None:
        args = parse_args(ASSIST_REQUIRED)
        self.assertTrue(args.basic_attack_assist)
        self.assertEqual(args.keyboard_layout, "qwerty")
        for option in (
            "--keyboard-layout",
            "--build-profile",
            "--verify-read-path",
            "--observation-profile",
            "--target-observation-profile",
        ):
            values = list(ASSIST_REQUIRED)
            index = values.index(option)
            del values[index:index + (1 if option == "--verify-read-path" else 2)]
            with self.subTest(option=option), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(values)
        conflicts = (
            ["--monitor-target-lock"],
            ["--dry-run-basic-attack"],
            ["--controlled-basic-attack-once"],
            ["--observe-active-slot"],
            ["--observe-target-lock"],
            ["--measure-target-lock-timing-once", "--timing-target-state", "absent"],
            ["--verify-active-combo-component"],
            ["--observe-combo-signal-candidates"],
            ["--observe-inactive-combo-signal-candidates"],
            ["--match-combo-correlation"],
            ["--arm-inactive-combo-signal-candidates"],
            ["--global-observation-hotkey"],
            ["--smoke-test"],
        )
        for conflict in conflicts:
            with self.subTest(conflict=conflict), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(ASSIST_REQUIRED + list(conflict))
        self.assertFalse(parse_args([]).basic_attack_assist)

    def test_application_shell_selects_assist_only_and_plain_startup_stays_isolated(self) -> None:
        application = QApplication.instance() or QApplication([])

        class Resources:
            def __init__(self, *_args: object, **kwargs: object) -> None:
                self.engine = kwargs["dry_run_engine"]
                self.controlled = kwargs["controlled_input_once"]
                self.status = None
                self.current_fact = None

            def start(self) -> bool:
                return True

            def shutdown(self) -> bool:
                return True

            def emergency_stop(self) -> None:
                return None

            def quit(self) -> None:
                return None

            def window_closed(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as directory:
            configuration = ConfigurationService(Path(directory))
            with patch(
                "dragonsword_accessibility.app._TargetLockMonitorApplicationResources",
                Resources,
            ):
                shell = ApplicationShell(
                    application,
                    parse_args(
                        ASSIST_REQUIRED
                        + [
                            "--basic-attack-max-actions",
                            "5",
                            "--basic-attack-interval-ms",
                            "400",
                        ]
                    ),
                    configuration=configuration,
                )
            try:
                self.assertTrue(shell.engine.basic_attack_assist_status().requested)
                self.assertEqual(
                    shell.engine.basic_attack_assist_status().action_limit,
                    5,
                )
                self.assertEqual(
                    shell.engine.basic_attack_assist_status().action_interval_ms,
                    400,
                )
                self.assertEqual(
                    shell.engine.snapshot().mode,
                    "BASIC_ATTACK ASSIST — FOREGROUND ONLY",
                )
                self.assertTrue(shell._monitor_resources.controlled)  # type: ignore[union-attr]
            finally:
                shell.shutdown()

            with patch(
                "dragonsword_accessibility.app._TargetLockMonitorApplicationResources",
                side_effect=AssertionError("plain startup must not construct monitoring"),
            ), patch(
                "dragonsword_accessibility.app.ControlledBasicAttackInputService",
                side_effect=AssertionError("plain startup must not construct native input"),
            ):
                plain = ApplicationShell(
                    application,
                    parse_args([]),
                    configuration=configuration,
                )
            plain.shutdown()


class RecurringEngineTests(unittest.TestCase):
    def test_fresh_present_before_f8_is_immediate_then_repeats_from_completion(self) -> None:
        engine, clock, sender, _foreground, _controller, _registrar = make_engine()
        try:
            self.assertIs(engine.basic_attack_assist_status().automation, AutomationState.DISABLED)
            publish(engine, clock, TargetLockFactState.PRESENT, 2)
            self.assertEqual(sender.click_calls, 0)

            self.assertTrue(engine.request_automation_toggle())
            self.assertEqual(sender.click_calls, 1)
            first_completion = clock.now_ns
            publish(engine, clock, TargetLockFactState.PRESENT, 3)
            self.assertEqual(sender.click_calls, 1)
            clock.now_ns = first_completion + 499_999_999
            publish(engine, clock, TargetLockFactState.PRESENT, 4)
            self.assertEqual(sender.click_calls, 1)
            clock.now_ns += 1
            publish(engine, clock, TargetLockFactState.PRESENT, 5)
            self.assertEqual(sender.click_calls, 2)
            self.assertEqual(engine.basic_attack_assist_status().action_count, 2)
        finally:
            engine.shutdown()

    def test_absent_to_present_while_enabled_is_one_immediate_action(self) -> None:
        engine, clock, sender, _foreground, _controller, _registrar = make_engine()
        try:
            self.assertTrue(engine.request_automation_toggle())
            publish(engine, clock, TargetLockFactState.ABSENT, 3)
            clock.now_ns += 2_000_000_000
            publish(engine, clock, TargetLockFactState.ABSENT, 4)
            self.assertEqual(sender.click_calls, 0)
            self.assertIs(engine.basic_attack_assist_status().automation, AutomationState.ENABLED)

            publish(engine, clock, TargetLockFactState.PRESENT, 5)
            self.assertEqual(sender.click_calls, 1)
            publish(engine, clock, TargetLockFactState.PRESENT, 6)
            self.assertEqual(sender.click_calls, 1)
        finally:
            engine.shutdown()

    def test_no_catch_up_overlap_queue_replay_or_reentrant_send(self) -> None:
        engine, clock, sender, _foreground, _controller, _registrar = make_engine()
        try:
            engine.request_automation_toggle()
            transaction = 3

            def reenter() -> None:
                nonlocal transaction
                transaction += 1
                publish(engine, clock, TargetLockFactState.PRESENT, transaction)

            sender.reentrant = reenter
            clock.now_ns += 10_000_000_000
            publish(engine, clock, TargetLockFactState.PRESENT, transaction)
            self.assertEqual(sender.click_calls, 1)
            publish(engine, clock, TargetLockFactState.PRESENT, transaction + 1)
            self.assertEqual(sender.click_calls, 1)
            self.assertFalse(engine.basic_attack_assist_status().action_executing)
        finally:
            engine.shutdown()

    def test_selected_intervals_are_immutable_and_do_not_leak_between_engines(self) -> None:
        for interval_ms in (400, 700):
            with self.subTest(interval_ms=interval_ms):
                engine, clock, sender, _foreground, _controller, _registrar = make_engine(
                    selected_policy=policy(interval_ms=interval_ms)
                )
                try:
                    selected = engine._basic_attack_assist_policy
                    assert selected is not None
                    with self.assertRaises(Exception):
                        selected.action_interval_ns = 500_000_000  # type: ignore[misc]
                    engine.request_automation_toggle()
                    publish(engine, clock, TargetLockFactState.PRESENT, 2)
                    self.assertEqual(sender.click_calls, 1)
                    completion_ns = clock.now_ns
                    clock.now_ns = completion_ns + interval_ms * 1_000_000 - 1
                    publish(engine, clock, TargetLockFactState.PRESENT, 3)
                    self.assertEqual(sender.click_calls, 1)
                    clock.now_ns += 1
                    publish(engine, clock, TargetLockFactState.PRESENT, 4)
                    self.assertEqual(sender.click_calls, 2)
                    self.assertEqual(
                        engine.basic_attack_assist_status().action_interval_ms,
                        interval_ms,
                    )
                finally:
                    engine.shutdown()

    def test_immediate_action_still_requires_fresh_identity_and_foreground_gates(self) -> None:
        engine, clock, sender, _foreground, _controller, _registrar = make_engine()
        try:
            engine.request_automation_toggle()
            stale = target_fact(
                TargetLockFactState.PRESENT,
                clock.now_ns - 250_000_001,
                2,
            )
            self.assertTrue(
                engine.update_dry_run_target_lock(
                    monitor_status(TargetLockFactState.PRESENT),
                    stale,
                )
            )
            self.assertEqual(sender.click_calls, 0)
            self.assertIs(
                engine.basic_attack_assist_status().decision_reason,
                BasicAttackDecisionReason.TARGET_STALE,
            )
        finally:
            engine.shutdown()

        changed = Locator([identity(), identity(process_id=43)])
        engine, clock, sender, _foreground, _controller, _registrar = make_engine(
            locator=changed
        )
        try:
            engine.request_automation_toggle()
            publish(engine, clock, TargetLockFactState.PRESENT, 2)
            self.assertEqual(sender.click_calls, 0)
            self.assertIs(
                engine.basic_attack_assist_status().decision_reason,
                BasicAttackDecisionReason.INPUT_REFUSED,
            )
        finally:
            engine.shutdown()

    def test_f8_disable_cancels_and_reenable_uses_only_a_fresh_current_fact(self) -> None:
        engine, clock, sender, _foreground, _controller, _registrar = make_engine()
        try:
            engine.request_automation_toggle()
            publish(engine, clock, TargetLockFactState.PRESENT, 2)
            self.assertEqual(sender.click_calls, 1)
            engine.request_automation_toggle()
            publish(engine, clock, TargetLockFactState.PRESENT, 3)
            self.assertEqual(sender.click_calls, 1)
            self.assertTrue(engine.request_automation_toggle())
            self.assertEqual(sender.click_calls, 2)
            clock.now_ns += 2_000_000_000
            self.assertEqual(sender.click_calls, 2)
        finally:
            engine.shutdown()

    def test_foreground_loss_clears_authority_and_restoration_alone_cannot_resume(self) -> None:
        foreground = Foreground(False)
        engine, clock, sender, _, _controller, _registrar = make_engine(
            foreground=foreground
        )
        try:
            engine.request_automation_toggle()
            publish(engine, clock, TargetLockFactState.PRESENT, 2)
            self.assertEqual(sender.click_calls, 0)
            self.assertIs(engine.basic_attack_assist_status().automation, AutomationState.ENABLED)
            foreground.matched = True
            clock.now_ns += 2_000_000_000
            self.assertEqual(sender.click_calls, 0)
            publish(engine, clock, TargetLockFactState.PRESENT, 4)
            self.assertEqual(sender.click_calls, 1)
        finally:
            engine.shutdown()

    def test_final_boundary_rechecks_fact_ages_after_foreground_resolution(self) -> None:
        for target_age_ns, foreground_age_ns in (
            (250_000_000, 500_000_000),
            (500_000_000, 250_000_000),
        ):
            with self.subTest(
                target_age_ns=target_age_ns,
                foreground_age_ns=foreground_age_ns,
            ):
                clock = Clock()
                sender = Sender(clock)
                foreground = Foreground(
                    clock=clock,
                    advance_ns=300_000_000,
                )
                selected_policy = BasicAttackAssistPolicy(
                    BasicAttackPolicy(
                        True,
                        2,
                        target_age_ns,
                        foreground_age_ns,
                        500_000_000,
                    ),
                    1_000_000_000,
                    120,
                    120_000_000_000,
                )
                engine, clock, sender, _foreground, _controller, _registrar = (
                    make_engine(
                        selected_policy=selected_policy,
                        sender=sender,
                        foreground=foreground,
                    )
                )
                try:
                    engine.request_automation_toggle()
                    publish(engine, clock, TargetLockFactState.PRESENT, 2)
                    self.assertEqual(foreground.calls, 1)
                    self.assertEqual(sender.click_calls, 0)
                    self.assertIs(
                        engine.basic_attack_assist_status().automation,
                        AutomationState.ENABLED,
                    )
                finally:
                    engine.shutdown()

    def test_action_and_enabled_duration_ceilings_disable_without_extra_input(self) -> None:
        engine, clock, sender, _foreground, _controller, _registrar = make_engine(
            selected_policy=policy(maximum_actions=2)
        )
        try:
            engine.request_automation_toggle()
            publish(engine, clock, TargetLockFactState.PRESENT, 2)
            clock.now_ns += 500_000_000
            publish(engine, clock, TargetLockFactState.PRESENT, 3)
            self.assertEqual(sender.click_calls, 2)
            self.assertEqual(sender.button_events, ["down", "up", "down", "up"])
            status = engine.basic_attack_assist_status()
            self.assertIs(status.automation, AutomationState.DISABLED)
            self.assertTrue(status.session_bound_reached)
            clock.now_ns += 10_000_000_000
            publish(engine, clock, TargetLockFactState.PRESENT, 5)
            self.assertEqual(sender.click_calls, 2)
            self.assertEqual(sender.release_calls, 0)
        finally:
            engine.shutdown()

        engine, clock, sender, _foreground, _controller, _registrar = make_engine(
            selected_policy=policy(maximum_duration_ns=2_000_000_000)
        )
        try:
            engine.request_automation_toggle()
            clock.now_ns += 2_000_000_000
            publish(engine, clock, TargetLockFactState.ABSENT, 2)
            self.assertEqual(sender.click_calls, 0)
            self.assertIs(engine.basic_attack_assist_status().automation, AutomationState.DISABLED)
            self.assertIs(
                engine.basic_attack_assist_status().decision_reason,
                BasicAttackDecisionReason.ENABLED_DURATION_REACHED,
            )
        finally:
            engine.shutdown()

    def test_limit_serializes_concurrent_duplicate_stale_and_post_disable_callbacks(self) -> None:
        engine, clock, sender, _foreground, _controller, _registrar = make_engine(
            selected_policy=policy(maximum_actions=1)
        )
        try:
            engine.request_automation_toggle()
            barrier = Barrier(9)
            results: list[bool] = []

            def deliver(transaction: int) -> None:
                barrier.wait()
                results.append(
                    publish(
                        engine,
                        clock,
                        TargetLockFactState.PRESENT,
                        transaction,
                    )
                )

            threads = [Thread(target=deliver, args=(3 + index,)) for index in range(8)]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join()

            self.assertEqual(results, [True] * 8)
            self.assertEqual(sender.click_calls, 1)
            self.assertEqual(sender.button_events, ["down", "up"])
            self.assertIs(
                engine.basic_attack_assist_status().automation,
                AutomationState.DISABLED,
            )
            self.assertFalse(engine.basic_attack_assist_status().current_action_available)

            for transaction in (3, 3, 2, 99):
                publish(engine, clock, TargetLockFactState.PRESENT, transaction)
            clock.now_ns += 10_000_000_000
            publish(engine, clock, TargetLockFactState.PRESENT, 100)
            self.assertEqual(sender.click_calls, 1)
        finally:
            engine.shutdown()

    def test_automatic_disable_keeps_monitoring_and_next_f8_gets_fresh_generation(self) -> None:
        engine, clock, sender, _foreground, _controller, _registrar = make_engine(
            selected_policy=policy(maximum_actions=1)
        )
        try:
            engine.request_automation_toggle()
            publish(engine, clock, TargetLockFactState.PRESENT, 2)
            self.assertEqual(sender.click_calls, 1)
            self.assertTrue(
                publish(engine, clock, TargetLockFactState.ABSENT, 4)
            )
            self.assertTrue(
                publish(engine, clock, TargetLockFactState.PRESENT, 5)
            )
            self.assertEqual(sender.click_calls, 1)

            self.assertTrue(engine.request_automation_toggle())
            fresh = engine.basic_attack_assist_status()
            self.assertEqual(fresh.action_count, 1)
            self.assertEqual(fresh.action_limit, 1)
            self.assertTrue(fresh.session_bound_reached)
            clock.now_ns += 2_000_000_000
            self.assertEqual(sender.click_calls, 2)
            self.assertTrue(engine.basic_attack_assist_status().session_bound_reached)
        finally:
            engine.shutdown()

    def test_partial_or_uncertain_delivery_is_terminal_and_requests_emergency(self) -> None:
        clock = Clock()
        sender = Sender(clock, delivered=1)
        engine, clock, sender, _foreground, _controller, _registrar = make_engine(
            sender=sender
        )
        emergencies: list[str] = []
        engine.attach_controlled_input_failure_handler(lambda: emergencies.append("stop"))
        try:
            engine.request_automation_toggle()
            publish(engine, clock, TargetLockFactState.PRESENT, 2)
            self.assertEqual(sender.click_calls, 1)
            self.assertEqual(sender.release_calls, 1)
            self.assertEqual(emergencies, ["stop"])
            self.assertIs(engine.basic_attack_assist_status().automation, AutomationState.DISABLED)
            self.assertIs(
                engine.basic_attack_assist_status().decision_reason,
                BasicAttackDecisionReason.INPUT_DELIVERY_FAILED,
            )
        finally:
            engine.shutdown()

    def test_f9_and_f10_revoke_before_cleanup_and_use_exact_hotkey_order(self) -> None:
        for command in (_Command.EMERGENCY_STOP, _Command.QUIT):
            with self.subTest(command=command):
                engine, _clock, _sender, _foreground, controller, registrar = make_engine()
                cleanup_observations: list[bool] = []
                if command is _Command.EMERGENCY_STOP:
                    controller._request_emergency_cleanup = lambda: cleanup_observations.append(
                        engine.snapshot().input_available
                    )
                else:
                    controller._request_quit_cleanup = lambda: cleanup_observations.append(
                        engine.snapshot().input_available
                    )
                engine.request_automation_toggle()
                controller._dispatch(controller._generation, command)
                self.assertEqual(cleanup_observations, [False])
                self.assertEqual(
                    registrar.registered,
                    [
                        (_HOTKEY_ID_F9, VK_F9),
                        (_HOTKEY_ID_F10, VK_F10),
                        (_HOTKEY_ID_F8, VK_F8),
                    ],
                )
                self.assertEqual(
                    registrar.unregistered,
                    [_HOTKEY_ID_F8, _HOTKEY_ID_F10, _HOTKEY_ID_F9],
                )
                engine.shutdown()


class PresentationAndStaticSafetyTests(unittest.TestCase):
    def test_stable_current_only_assist_presentation(self) -> None:
        engine, _clock, _sender, _foreground, _controller, _registrar = make_engine(
            selected_policy=policy(maximum_actions=5)
        )
        window = MainWindow(
            engine,
            shutdown_on_close=False,
            shutdown_callback=lambda: None,
            emergency_stop_callback=lambda: None,
            target_lock_monitoring=True,
            basic_attack_assist=True,
            quit_callback=lambda: None,
        )
        try:
            self.assertEqual(
                window._dry_run_banner.text(),
                "BASIC_ATTACK ASSIST — FOREGROUND ONLY",
            )
            self.assertEqual(window._mode_value.text(), "BASIC_ATTACK ASSIST — FOREGROUND ONLY")
            self.assertEqual(window._dry_run_count_value.text(), "0 / 5")
            self.assertEqual(window._assist_interval_value.text(), "500 ms")
            self.assertEqual(window._assist_action_ceiling_value.text(), "5")
            self.assertEqual(window._assist_duration_ceiling_value.text(), "2 minutes")
            self.assertEqual(
                window._assist_first_action_value.text(),
                "Immediate on fresh target",
            )
            self.assertEqual(
                window._assist_subsequent_cadence_value.text(),
                "Completion-based",
            )
            shortcut_keys = {
                shortcut.key().toString()
                for shortcut in window.findChildren(QShortcut)
            }
            self.assertNotIn("F8", shortcut_keys)
            self.assertEqual(shortcut_keys, {"F9", "F10"})
            visible_text = {label.text() for label in window.findChildren(QLabel)}
            for hidden_row in (
                "Memory service",
                "Build validation",
                "Validation detail",
                "Read path verification",
                "Active party slot",
                "Target lock",
                "Active combo component",
                "Combo signal candidates",
                "Inactive-slot candidate observation",
                "Categorical combo correlation",
                "Armed inactive-slot observation",
            ):
                self.assertNotIn(hidden_row, visible_text)
            reading = TargetLockMonitorStatus(
                TargetLockMonitorState.READING,
                TargetLockMonitorReason.READING,
                None,
                False,
            )
            stable_decision = window._dry_run_decision_value.text()
            stable_action = window._dry_run_proposal_value.text()
            stable_count = window._dry_run_count_value.text()
            self.assertTrue(engine.update_dry_run_target_lock(reading, None))
            self.assertEqual(window._dry_run_decision_value.text(), stable_decision)
            self.assertEqual(window._dry_run_proposal_value.text(), stable_action)
            self.assertEqual(window._dry_run_count_value.text(), stable_count)
            window.show_target_lock_monitor_status(reading, None)
            self.assertEqual(window._target_lock_monitor_status_value.text(), "Running")
            self.assertNotIn("Reading", window._target_lock_monitor_fact_value.text())
            self.assertIn(window._session_bound_value.text(), {"Unavailable", "Active", "Reached"})
            rendered = " ".join(
                (
                    window._mode_value.text(),
                    window._dry_run_decision_value.text(),
                    window._dry_run_count_value.text(),
                    window._dry_run_proposal_value.text(),
                    window._session_bound_value.text(),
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

    def test_allowlist_layout_and_native_input_boundary_remain_exact(self) -> None:
        qwerty = ActionBindingPreset(KeyboardLayout.QWERTY)
        azerty = ActionBindingPreset(KeyboardLayout.AZERTY)
        self.assertIs(qwerty.basic_attack_kind, PhysicalInputKind.LEFT_MOUSE_BUTTON)
        self.assertIs(azerty.basic_attack_kind, PhysicalInputKind.LEFT_MOUSE_BUTTON)
        self.assertFalse(qwerty.basic_attack_layout_dependent)
        self.assertFalse(azerty.basic_attack_layout_dependent)
        engine, _clock, _sender, _foreground, _controller, _registrar = make_engine()
        try:
            self.assertEqual(engine.snapshot().allowed_inputs, (CombatAction.BASIC_ATTACK.value,))
        finally:
            engine.shutdown()

        root = Path("src/dragonsword_accessibility")
        send_input_files: list[Path] = []
        direct_service_senders: list[Path] = []
        for path in root.rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if "SendInput" in source:
                send_input_files.append(path)
            tree = ast.parse(source)
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "send"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "_input_service"
                for node in ast.walk(tree)
            ):
                direct_service_senders.append(path)
        self.assertEqual(send_input_files, [root / "services" / "input.py"])
        self.assertEqual(direct_service_senders, [root / "engine.py"])

        combined = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (
                root / "engine.py",
                root / "services" / "basic_attack_dry_run.py",
            )
        )
        for forbidden in (
            "WriteProcessMemory",
            "PostMessage",
            "SendMessage",
            "SetWindowsHookEx",
            "GetAsyncKeyState",
            "screenshot",
            "OCR",
            "pydirectinput",
            "inject",
            "network",
            "logging",
        ):
            self.assertNotIn(forbidden, combined)


if __name__ == "__main__":
    unittest.main()
