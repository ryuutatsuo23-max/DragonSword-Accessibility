from __future__ import annotations

from contextlib import redirect_stderr
import io
from pathlib import Path
import unittest

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import parse_args
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    ExecutableIdentity,
)
from dragonsword_accessibility.models import (
    AutomationState,
    BasicAttackDecisionReason,
    BasicAttackProposal,
    CombatAction,
    ForegroundFactState,
    ForegroundGateReason,
    TargetLockFact,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
)
from dragonsword_accessibility.services.basic_attack_dry_run import (
    APPROVED_BASIC_ATTACK_DRY_RUN_POLICY,
    GlobalBasicAttackDryRunHotkeyController,
    _Command,
)
from dragonsword_accessibility.services.input import (
    ActionBindingPreset,
    ControlledBasicAttackInputService,
    ControlledInputAuthority,
    ControlledInputReason,
    ControlledInputRequest,
    KeyboardLayout,
    PhysicalInputKind,
    WindowsLeftClickSender,
    _BASIC_ATTACK_HOLD_SECONDS,
    _MOUSEEVENTF_LEFTDOWN,
    _MOUSEEVENTF_LEFTUP,
)
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.services.windows_coordination import (
    ForegroundCheckResult,
    ForegroundCheckStatus,
)
from dragonsword_accessibility.ui.main_window import MainWindow


CONTROLLED_REQUIRED = [
    "--controlled-basic-attack-once",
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
    def __init__(self, delivered: int = 2) -> None:
        self.delivered = delivered
        self.click_calls = 0
        self.release_calls = 0

    def supported(self) -> bool:
        return True

    def send_left_click(self) -> int:
        self.click_calls += 1
        return self.delivered

    def release_left_button(self) -> int:
        self.release_calls += 1
        return 1


class Locator:
    def __init__(self, identities: list[ExecutableIdentity]) -> None:
        self.identities = identities
        self.calls = 0

    def locate(self, _process_name: str, _module_name: str) -> ExecutableIdentity:
        value = self.identities[min(self.calls, len(self.identities) - 1)]
        self.calls += 1
        return value


class Foreground:
    def __init__(self, matched: bool = True) -> None:
        self.matched = matched
        self.calls: list[int] = []

    def check(self, process_id: int) -> ForegroundCheckResult:
        self.calls.append(process_id)
        return ForegroundCheckResult(
            (
                ForegroundCheckStatus.MATCHED
                if self.matched
                else ForegroundCheckStatus.REFUSED
            ),
            (
                ForegroundGateReason.MATCHED
                if self.matched
                else ForegroundGateReason.MISMATCH
            ),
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


def build_profile() -> BuildProfile:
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


def proposal(*, attempt_generation: int = 1) -> BasicAttackProposal:
    return BasicAttackProposal(
        CombatAction.BASIC_ATTACK,
        1_000_000_000,
        1_100_000_000,
        1,
        1,
        0,
        7,
        1,
        1,
        1,
        0,
        attempt_generation,
    )


def authority(value: BasicAttackProposal | None = None) -> ControlledInputAuthority:
    return ControlledInputAuthority(
        value or proposal(),
        TargetLockFactState.PRESENT,
        1_000_000_000,
        250_000_000,
        ForegroundFactState.MATCHED,
        1_000_000_000,
        250_000_000,
    )


def configured_service(
    *,
    clock: Clock | None = None,
    sender: Sender | None = None,
    locator: Locator | None = None,
    foreground: Foreground | None = None,
    layout: KeyboardLayout = KeyboardLayout.QWERTY,
) -> tuple[ControlledBasicAttackInputService, Sender, Locator, Foreground, Clock]:
    selected_clock = clock or Clock(1_050_000_000)
    selected_sender = sender or Sender()
    selected_locator = locator or Locator([identity()])
    selected_foreground = foreground or Foreground()
    service = ControlledBasicAttackInputService(
        ActionBindingPreset(layout),
        sender=selected_sender,
        clock=selected_clock,
    )
    service.configure_target(build_profile(), selected_locator, selected_foreground)
    return (
        service,
        selected_sender,
        selected_locator,
        selected_foreground,
        selected_clock,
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


def target_fact(state: TargetLockFactState, now_ns: int, transaction: int) -> TargetLockFact:
    return TargetLockFact(state, now_ns, 7, 1, transaction, now_ns)


class BindingAndCliTests(unittest.TestCase):
    def test_qwerty_and_azerty_are_typed_but_basic_attack_is_layout_independent(self) -> None:
        qwerty = ActionBindingPreset(KeyboardLayout.QWERTY)
        azerty = ActionBindingPreset(KeyboardLayout.AZERTY)
        self.assertEqual(qwerty.basic_attack_kind, PhysicalInputKind.LEFT_MOUSE_BUTTON)
        self.assertEqual(azerty.basic_attack_kind, PhysicalInputKind.LEFT_MOUSE_BUTTON)
        self.assertFalse(qwerty.basic_attack_layout_dependent)
        self.assertFalse(azerty.basic_attack_layout_dependent)

    def test_cli_requires_all_prerequisites_and_layout(self) -> None:
        args = parse_args(CONTROLLED_REQUIRED)
        self.assertTrue(args.controlled_basic_attack_once)
        self.assertEqual(args.keyboard_layout, "qwerty")
        for option in (
            "--keyboard-layout",
            "--build-profile",
            "--verify-read-path",
            "--observation-profile",
            "--target-observation-profile",
        ):
            values = list(CONTROLLED_REQUIRED)
            index = values.index(option)
            del values[index:index + (1 if option == "--verify-read-path" else 2)]
            with self.subTest(option=option), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(values)

    def test_cli_is_mutually_exclusive_and_plain_and_dry_run_remain_isolated(self) -> None:
        self.assertFalse(parse_args([]).controlled_basic_attack_once)
        dry = parse_args(
            [
                "--dry-run-basic-attack",
                "--build-profile",
                "build.json",
                "--verify-read-path",
                "--observation-profile",
                "active.json",
                "--target-observation-profile",
                "target.json",
            ]
        )
        self.assertFalse(dry.controlled_basic_attack_once)
        self.assertIsNone(dry.keyboard_layout)
        for conflict in (
            ["--dry-run-basic-attack"],
            ["--monitor-target-lock"],
            ["--observe-target-lock"],
            ["--measure-target-lock-timing-once", "--timing-target-state", "absent"],
            ["--arm-inactive-combo-signal-candidates"],
            ["--global-observation-hotkey"],
            ["--smoke-test"],
        ):
            with self.subTest(conflict=conflict), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(CONTROLLED_REQUIRED + conflict)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["--keyboard-layout", "azerty"])


class ControlledInputServiceTests(unittest.TestCase):
    def test_native_sender_preserves_bounded_hold_between_down_and_up(self) -> None:
        calls: list[tuple[int, tuple[int, ...], int]] = []
        sequence: list[tuple[str, object]] = []

        class Api:
            @staticmethod
            def SendInput(count: int, events: object, size: int) -> int:
                flags = (int(events._obj.mi.dwFlags),)
                calls.append((count, flags, size))
                sequence.append(("input", flags))
                return count

        def sleep(seconds: float) -> None:
            sequence.append(("sleep", seconds))

        sender = WindowsLeftClickSender(
            platform="win32",
            api=Api(),
            sleeper=sleep,
        )
        self.assertEqual(sender.send_left_click(), 2)
        self.assertEqual(
            calls,
            [
                (1, (_MOUSEEVENTF_LEFTDOWN,), calls[0][2]),
                (1, (_MOUSEEVENTF_LEFTUP,), calls[0][2]),
            ],
        )
        self.assertEqual(
            sequence,
            [
                ("input", (_MOUSEEVENTF_LEFTDOWN,)),
                ("sleep", _BASIC_ATTACK_HOLD_SECONDS),
                ("input", (_MOUSEEVENTF_LEFTUP,)),
            ],
        )

    def test_one_complete_transaction_consumes_authority_and_cannot_replay(self) -> None:
        service, sender, locator, foreground, _clock = configured_service()
        request = ControlledInputRequest(proposal())
        self.assertTrue(service.replace_authority(authority(request.proposal)))
        result = service.send(request)
        self.assertTrue(result.delivered)
        self.assertEqual(result.reason, ControlledInputReason.DELIVERED)
        self.assertEqual(sender.click_calls, 1)
        self.assertEqual(sender.release_calls, 0)
        self.assertEqual(locator.calls, 2)
        self.assertEqual(foreground.calls, [42])
        self.assertEqual(service.delivered_count, 1)
        self.assertFalse(service.available)
        replay = service.send(request)
        self.assertFalse(replay.delivered)
        self.assertEqual(replay.reason, ControlledInputReason.ACTION_LIMIT_REACHED)
        self.assertEqual(sender.click_calls, 1)

    def test_absent_stale_malformed_and_generation_mismatch_send_nothing(self) -> None:
        cases: list[tuple[str, ControlledInputAuthority, ControlledInputRequest]] = []
        absent = authority()
        object.__setattr__(absent, "target_state", TargetLockFactState.ABSENT)
        cases.append(("absent", absent, ControlledInputRequest(absent.proposal)))
        stale = authority()
        object.__setattr__(stale, "target_observed_at_ns", 1)
        cases.append(("stale", stale, ControlledInputRequest(stale.proposal)))
        mismatch = authority()
        cases.append(
            (
                "generation",
                mismatch,
                ControlledInputRequest(proposal(attempt_generation=2)),
            )
        )
        for label, selected_authority, request in cases:
            service, sender, _locator, _foreground, _clock = configured_service()
            accepted = service.replace_authority(selected_authority)
            if label == "absent":
                self.assertFalse(accepted)
            else:
                self.assertTrue(accepted)
                result = service.send(request)
                self.assertFalse(result.delivered)
            self.assertEqual(sender.click_calls, 0)

    def test_process_or_foreground_change_refuses_without_delivery(self) -> None:
        changed = identity(process_id=43)
        service, sender, _locator, _foreground, _clock = configured_service(
            locator=Locator([identity(), changed])
        )
        self.assertTrue(service.replace_authority(authority()))
        result = service.send(ControlledInputRequest(proposal()))
        self.assertEqual(result.reason, ControlledInputReason.PROCESS_CHANGED)
        self.assertEqual(sender.click_calls, 0)

        service, sender, _locator, _foreground, _clock = configured_service(
            foreground=Foreground(False)
        )
        self.assertTrue(service.replace_authority(authority()))
        result = service.send(ControlledInputRequest(proposal()))
        self.assertEqual(result.reason, ControlledInputReason.FOREGROUND_MISMATCH)
        self.assertEqual(sender.click_calls, 0)

    def test_partial_delivery_is_failure_with_release_and_emergency_category(self) -> None:
        service, sender, _locator, _foreground, _clock = configured_service(
            sender=Sender(1)
        )
        self.assertTrue(service.replace_authority(authority()))
        result = service.send(ControlledInputRequest(proposal()))
        self.assertFalse(result.delivered)
        self.assertTrue(result.emergency_shutdown_required)
        self.assertEqual(result.reason, ControlledInputReason.PARTIAL_DELIVERY)
        self.assertEqual(sender.click_calls, 1)
        self.assertEqual(sender.release_calls, 1)
        self.assertEqual(service.delivered_count, 0)
        self.assertFalse(service.available)


class EngineAndPresentationTests(unittest.TestCase):
    def setUp(self) -> None:
        QApplication.instance() or QApplication([])

    def make_engine(
        self,
        *,
        sender: Sender | None = None,
    ) -> tuple[CombatEngine, Clock, Sender, GlobalBasicAttackDryRunHotkeyController]:
        clock = Clock()
        service, selected_sender, _locator, _foreground, _ = configured_service(
            clock=clock,
            sender=sender,
        )
        engine = CombatEngine(
            BuildValidationMemoryService(),
            service,
            dry_run_policy=APPROVED_BASIC_ATTACK_DRY_RUN_POLICY,
            dry_run_clock=clock,
            controlled_input_once=True,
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
        return engine, clock, selected_sender, controller

    def test_absent_and_f8_disable_before_delivery_send_zero(self) -> None:
        engine, clock, sender, _controller = self.make_engine()
        self.assertTrue(engine.request_automation_toggle())
        clock.now_ns += 1_000_000_000
        engine.update_dry_run_target_lock(
            monitor_status(TargetLockFactState.ABSENT),
            target_fact(TargetLockFactState.ABSENT, clock.now_ns, 2),
        )
        self.assertEqual(sender.click_calls, 0)
        self.assertTrue(engine.request_automation_toggle())
        engine.update_dry_run_target_lock(
            monitor_status(TargetLockFactState.PRESENT),
            target_fact(TargetLockFactState.PRESENT, clock.now_ns, 3),
        )
        clock.now_ns += 1_000_000_000
        engine.update_dry_run_target_lock(
            monitor_status(TargetLockFactState.PRESENT),
            target_fact(TargetLockFactState.PRESENT, clock.now_ns, 4),
        )
        self.assertEqual(sender.click_calls, 0)

    def test_fresh_present_f8_and_foreground_deliver_exactly_once_then_disable(self) -> None:
        engine, clock, sender, _controller = self.make_engine()
        engine.update_dry_run_target_lock(
            monitor_status(TargetLockFactState.PRESENT),
            target_fact(TargetLockFactState.PRESENT, clock.now_ns, 2),
        )
        self.assertTrue(engine.request_automation_toggle())
        self.assertEqual(sender.click_calls, 0)
        clock.now_ns += 1_000_000_000
        engine.update_dry_run_target_lock(
            monitor_status(TargetLockFactState.PRESENT),
            target_fact(TargetLockFactState.PRESENT, clock.now_ns, 3),
        )
        self.assertEqual(sender.click_calls, 1)
        status = engine.controlled_basic_attack_status()
        self.assertEqual(status.action_count, 1)
        self.assertEqual(status.action_limit, 1)
        self.assertEqual(status.automation, AutomationState.DISABLED)
        self.assertEqual(
            status.decision_reason,
            BasicAttackDecisionReason.BASIC_ATTACK_DELIVERED,
        )
        self.assertFalse(status.current_action_available)
        for transaction in (4, 5, 6):
            clock.now_ns += 1_000_000_000
            engine.update_dry_run_target_lock(
                monitor_status(TargetLockFactState.PRESENT),
                target_fact(
                    TargetLockFactState.PRESENT,
                    clock.now_ns,
                    transaction,
                ),
            )
        self.assertEqual(sender.click_calls, 1)
        self.assertFalse(engine.request_automation_toggle())

    def test_partial_native_delivery_requests_emergency_cleanup(self) -> None:
        engine, clock, sender, _controller = self.make_engine(sender=Sender(1))
        cleanup: list[str] = []
        engine.attach_controlled_input_failure_handler(
            lambda: cleanup.append("monitor cleanup")
        )
        engine.update_dry_run_target_lock(
            monitor_status(TargetLockFactState.PRESENT),
            target_fact(TargetLockFactState.PRESENT, clock.now_ns, 2),
        )
        self.assertTrue(engine.request_automation_toggle())
        clock.now_ns += 1_000_000_000
        engine.update_dry_run_target_lock(
            monitor_status(TargetLockFactState.PRESENT),
            target_fact(TargetLockFactState.PRESENT, clock.now_ns, 3),
        )
        self.assertEqual(sender.click_calls, 1)
        self.assertEqual(sender.release_calls, 1)
        self.assertEqual(cleanup, ["monitor cleanup"])
        self.assertEqual(engine.controlled_basic_attack_status().action_count, 0)
        self.assertEqual(engine.snapshot().automation, AutomationState.DISABLED)

    def test_global_f9_and_f10_revoke_input_before_hotkeys_and_owner_cleanup(self) -> None:
        for command in (_Command.EMERGENCY_STOP, _Command.QUIT):
            with self.subTest(command=command):
                engine, _clock, _sender, controller = self.make_engine()
                events: list[str] = []
                service = engine._input_service
                original_stop = service.emergency_stop

                def revoke() -> None:
                    events.append("input revoked")
                    original_stop()

                service.emergency_stop = revoke  # type: ignore[method-assign]
                registrar = controller._registrar
                original_unregister = registrar.unregister

                def unregister(hotkey_id: int) -> bool:
                    events.append(f"unregister {hotkey_id}")
                    return original_unregister(hotkey_id)

                registrar.unregister = unregister  # type: ignore[method-assign]
                controller._request_emergency_cleanup = lambda: events.append(
                    "owner cleanup"
                )
                controller._request_quit_cleanup = lambda: events.append("owner cleanup")
                generation = controller._generation
                assert generation is not None
                controller._dispatch(generation, command)
                self.assertEqual(events[0], "input revoked")
                self.assertEqual(events[-1], "owner cleanup")
                self.assertEqual(len([e for e in events if e.startswith("unregister")]), 3)

    def test_primary_labels_do_not_flicker_during_reading(self) -> None:
        engine, clock, _sender, _controller = self.make_engine()
        window = MainWindow(
            engine,
            shutdown_on_close=False,
            shutdown_callback=lambda: None,
            emergency_stop_callback=lambda: None,
            target_lock_monitoring=True,
            controlled_basic_attack_once=True,
            quit_callback=lambda: None,
        )
        present_status = monitor_status(TargetLockFactState.PRESENT)
        present = target_fact(TargetLockFactState.PRESENT, clock.now_ns, 2)
        window.show_target_lock_monitor_status(present_status, present)
        self.assertEqual(window._target_lock_monitor_status_value.text(), "Running")
        self.assertEqual(window._foreground_value.text(), "Yes")
        self.assertEqual(window._target_lock_monitor_fact_value.text(), "Present")
        window.show_target_lock_monitor_status(
            TargetLockMonitorStatus(
                TargetLockMonitorState.READING,
                TargetLockMonitorReason.READING,
                None,
                False,
            ),
            None,
        )
        self.assertEqual(window._target_lock_monitor_status_value.text(), "Running")
        self.assertEqual(window._foreground_value.text(), "Yes")
        self.assertEqual(window._target_lock_monitor_fact_value.text(), "Present")
        self.assertEqual(
            window._dry_run_banner.text(),
            "CONTROLLED INPUT — ONE BASIC_ATTACK MAXIMUM",
        )
        self.assertEqual(window._mode_value.text(), "ONE ACTION")
        window.close()


class StaticSafetyBoundaryTests(unittest.TestCase):
    def test_native_input_exists_only_in_the_authoritative_service(self) -> None:
        root = Path("src/dragonsword_accessibility")
        input_path = root / "services" / "input.py"
        input_source = input_path.read_text(encoding="utf-8")
        self.assertIn("class ControlledBasicAttackInputService", input_source)
        self.assertIn("SendInput", input_source)
        self.assertIn("_ALLOWLIST = frozenset({CombatAction.BASIC_ATTACK.value})", input_source)
        for path in root.rglob("*.py"):
            if path == input_path:
                continue
            source = path.read_text(encoding="utf-8")
            for forbidden in (
                "SendInput",
                "mouse_event",
                "keybd_event",
                "PostMessage",
                "SendMessage",
                "SetWindowsHookEx",
            ):
                self.assertNotIn(forbidden, source, path)

    def test_controlled_service_has_no_background_or_persistence_surface(self) -> None:
        source = Path(
            "src/dragonsword_accessibility/services/input.py"
        ).read_text(encoding="utf-8")
        for forbidden in (
            "WriteProcessMemory",
            "CreateRemoteThread",
            "SetWindowsHookEx",
            "PostMessage",
            "SendMessage",
            "screenshot",
            "capture",
            "OCR",
            "socket",
            "requests",
            "open(",
            "write_text",
            "write_bytes",
            "retry",
            "poll",
        ):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
