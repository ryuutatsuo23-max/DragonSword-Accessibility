from __future__ import annotations

import ctypes
from ctypes import wintypes
from contextlib import redirect_stderr
from dataclasses import fields
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import build_engine, parse_args
from tests.test_observation_lease_wiring import build_leased_engine
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.models import (
    ArmedInactiveComboState,
    ForegroundGateReason,
    GlobalHotkeyRegistrationState,
    GlobalHotkeyResult,
    GlobalHotkeyTriggerState,
)
from dragonsword_accessibility.services.global_hotkeys import (
    MOD_NOREPEAT,
    VK_F7,
    VK_F9,
    VK_F10,
    WM_HOTKEY,
    GlobalHotkeyNativeEventFilter,
    GlobalObservationHotkeyController,
    WindowsGlobalHotkeyRegistrar,
)
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.ui.main_window import MainWindow
from tests.test_armed_inactive_combo import (
    COUNTDOWN_MS,
    READY_WINDOW_MS,
    SyntheticForeground,
    refused,
)
import tests.test_armed_inactive_combo as armed_tests

import dragonsword_accessibility.services.global_hotkeys as hotkeys


class FakeRegistrar:
    def __init__(self) -> None:
        self.supported = True
        self.register_calls: list[tuple[int, int]] = []
        self.unregister_calls: list[int] = []
        self.fail_register_at: int | None = None
        self.raise_register_at: int | None = None
        self.fail_unregister: set[int] = set()
        self.raise_unregister: set[int] = set()

    def register(self, hotkey_id: int, virtual_key: int) -> bool:
        self.register_calls.append((hotkey_id, virtual_key))
        call = len(self.register_calls)
        if call == self.raise_register_at:
            raise RuntimeError("private native registration failure")
        return call != self.fail_register_at

    def unregister(self, hotkey_id: int) -> bool:
        self.unregister_calls.append(hotkey_id)
        if hotkey_id in self.raise_unregister:
            raise RuntimeError("private native cleanup failure")
        return hotkey_id not in self.fail_unregister


class FakeSignal:
    def __init__(self) -> None:
        self.listeners: list[object] = []

    def connect(self, listener: object) -> None:
        self.listeners.append(listener)


class FakeApplication:
    def __init__(self) -> None:
        self.aboutToQuit = FakeSignal()
        self.installed: list[object] = []
        self.removed: list[object] = []
        self.quit_calls = 0
        self.fail_install = False
        self.fail_remove = False

    def thread(self) -> object:
        return QThread.currentThread()

    def installNativeEventFilter(self, event_filter: object) -> None:
        if self.fail_install:
            raise RuntimeError("private filter installation failure")
        self.installed.append(event_filter)

    def removeNativeEventFilter(self, event_filter: object) -> None:
        self.removed.append(event_filter)
        if self.fail_remove:
            raise RuntimeError("private filter cleanup failure")

    def quit(self) -> None:
        self.quit_calls += 1


class FakeEngine:
    def __init__(self, ready: list[bool] | None = None) -> None:
        self.ready = ready or [True, True]
        self.ready_calls = 0
        self.arm_calls = 0
        self.arm_result = True
        self.emergency_calls = 0
        self.shutdown_calls = 0
        self.refusals: list[bool] = []
        self.raise_ready = False
        self.raise_arm = False
        self.raise_emergency = False
        self.raise_shutdown = False
        self.raise_refusal = False

    def global_hotkey_registration_ready(self) -> bool:
        if self.raise_ready:
            raise RuntimeError("private readiness callback failure")
        index = min(self.ready_calls, len(self.ready) - 1)
        self.ready_calls += 1
        return self.ready[index]

    def request_global_inactive_combo(self) -> bool:
        if self.raise_arm:
            raise RuntimeError("private observation callback failure")
        self.arm_calls += 1
        return self.arm_result

    def global_hotkey_refused(self, *, error: bool) -> None:
        if self.raise_refusal:
            raise RuntimeError("private refusal callback failure")
        self.refusals.append(error)

    def emergency_stop(self) -> None:
        if self.raise_emergency:
            raise RuntimeError("private emergency callback failure")
        self.emergency_calls += 1

    def shutdown(self) -> None:
        if self.raise_shutdown:
            raise RuntimeError("private shutdown callback failure")
        self.shutdown_calls += 1


class FakeUser32:
    def __init__(self) -> None:
        self.register_calls: list[tuple[object, int, int, int]] = []
        self.unregister_calls: list[tuple[object, int]] = []

    def RegisterHotKey(
        self, window: object, hotkey_id: int, modifiers: int, virtual_key: int
    ) -> bool:
        self.register_calls.append((window, hotkey_id, modifiers, virtual_key))
        return True

    def UnregisterHotKey(self, window: object, hotkey_id: int) -> bool:
        self.unregister_calls.append((window, hotkey_id))
        return True


def make_controller(
    *,
    engine: FakeEngine | CombatEngine | None = None,
    registrar: FakeRegistrar | None = None,
    application: FakeApplication | None = None,
    request_quit: object | None = None,
) -> tuple[GlobalObservationHotkeyController, object, FakeRegistrar, FakeApplication]:
    actual_engine = engine or FakeEngine()
    actual_registrar = registrar or FakeRegistrar()
    actual_application = application or FakeApplication()
    controller = GlobalObservationHotkeyController(
        application=actual_application,
        engine=actual_engine,
        registrar=actual_registrar,
        request_quit=request_quit or actual_application.quit,
    )
    return controller, actual_engine, actual_registrar, actual_application


def deliver(
    application: FakeApplication,
    hotkey_id: int,
    virtual_key: int,
    *,
    event_type: bytes = b"windows_generic_MSG",
    message_type: int = WM_HOTKEY,
    modifiers: int = 0,
) -> tuple[bool, int]:
    message = wintypes.MSG()
    message.message = message_type
    message.wParam = hotkey_id
    message.lParam = modifiers | (virtual_key << 16)
    event_filter = application.installed[0]
    return event_filter.nativeEventFilter(event_type, ctypes.addressof(message))


class GlobalHotkeyUnitTests(unittest.TestCase):
    def test_private_ids_are_distinct_in_range_and_map_to_exact_commands(self) -> None:
        self.assertEqual(
            (
                hotkeys._HOTKEY_ID_F9,
                hotkeys._HOTKEY_ID_F10,
                hotkeys._HOTKEY_ID_F7,
            ),
            (0x0000, 0x0001, 0x0002),
        )
        expected = {
            hotkeys._HOTKEY_ID_F9: (VK_F9, hotkeys._Command.EMERGENCY_STOP),
            hotkeys._HOTKEY_ID_F10: (VK_F10, hotkeys._Command.QUIT),
            hotkeys._HOTKEY_ID_F7: (VK_F7, hotkeys._Command.OBSERVE),
        }
        self.assertEqual(hotkeys._EXPECTED, expected)
        self.assertEqual(len(expected), 3)
        self.assertEqual(len(set(expected)), 3)
        for hotkey_id in expected:
            self.assertGreaterEqual(hotkey_id, 0x0000)
            self.assertLessEqual(hotkey_id, 0xBFFF)

    def test_windows_binding_uses_null_hwnd_norepeat_and_exact_keys(self) -> None:
        api = FakeUser32()
        registrar = WindowsGlobalHotkeyRegistrar(platform="win32", api=api)
        for hotkey_id, virtual_key in (
            (hotkeys._HOTKEY_ID_F9, VK_F9),
            (hotkeys._HOTKEY_ID_F10, VK_F10),
            (hotkeys._HOTKEY_ID_F7, VK_F7),
        ):
            self.assertTrue(registrar.register(hotkey_id, virtual_key))
        self.assertEqual(
            [(call[0], call[2], call[3]) for call in api.register_calls],
            [(None, MOD_NOREPEAT, VK_F9), (None, MOD_NOREPEAT, VK_F10),
             (None, MOD_NOREPEAT, VK_F7)],
        )

    def test_registration_order_is_f9_f10_f7_and_f7_is_last(self) -> None:
        controller, _, registrar, application = make_controller()
        self.assertTrue(controller.setup())
        self.assertEqual(
            [virtual_key for _, virtual_key in registrar.register_calls],
            [VK_F9, VK_F10, VK_F7],
        )
        self.assertEqual(len(application.installed), 1)

    def test_registration_failures_and_exceptions_roll_back_in_reverse(self) -> None:
        cases = (
            (1, False, []),
            (2, False, [hotkeys._HOTKEY_ID_F9]),
            (3, False, [hotkeys._HOTKEY_ID_F10, hotkeys._HOTKEY_ID_F9]),
            (1, True, []),
            (2, True, [hotkeys._HOTKEY_ID_F9]),
            (3, True, [hotkeys._HOTKEY_ID_F10, hotkeys._HOTKEY_ID_F9]),
        )
        for index, raises, rollback in cases:
            with self.subTest(index=index, raises=raises):
                registrar = FakeRegistrar()
                if raises:
                    registrar.raise_register_at = index
                else:
                    registrar.fail_register_at = index
                controller, engine, _, application = make_controller(
                    registrar=registrar
                )
                self.assertFalse(controller.setup())
                self.assertEqual(registrar.unregister_calls, rollback)
                self.assertEqual(
                    controller.result().registration,
                    GlobalHotkeyRegistrationState.ERROR
                    if raises else GlobalHotkeyRegistrationState.REFUSED,
                )
                self.assertEqual(engine.arm_calls, 0)
                self.assertEqual(application.removed, application.installed)

    def test_f9_or_f10_failure_prevents_any_f7_registration(self) -> None:
        for failure in (1, 2):
            registrar = FakeRegistrar()
            registrar.fail_register_at = failure
            controller, _, _, _ = make_controller(registrar=registrar)
            controller.setup()
            self.assertNotIn(
                VK_F7, [virtual_key for _, virtual_key in registrar.register_calls]
            )

    def test_unsupported_platform_and_filter_install_failure_are_categorical(self) -> None:
        registrar = FakeRegistrar()
        registrar.supported = False
        controller, _, _, application = make_controller(registrar=registrar)
        self.assertFalse(controller.setup())
        self.assertEqual(application.installed, [])
        self.assertEqual(
            controller.result().registration, GlobalHotkeyRegistrationState.REFUSED
        )
        application = FakeApplication()
        application.fail_install = True
        controller, _, registrar, _ = make_controller(application=application)
        self.assertFalse(controller.setup())
        self.assertEqual(registrar.register_calls, [])
        self.assertEqual(
            controller.result().registration, GlobalHotkeyRegistrationState.ERROR
        )

    def test_no_filter_or_registration_before_ready_and_ui_recheck(self) -> None:
        engine = FakeEngine([False])
        controller, _, registrar, application = make_controller(engine=engine)
        self.assertFalse(controller.setup())
        self.assertEqual(registrar.register_calls, [])
        self.assertEqual(application.installed, [])

    def test_readiness_callback_exception_fails_closed_before_native_setup(self) -> None:
        engine = FakeEngine()
        engine.raise_ready = True
        controller, _, registrar, application = make_controller(engine=engine)
        self.assertFalse(controller.setup())
        self.assertEqual(registrar.register_calls, [])
        self.assertEqual(application.installed, [])
        self.assertEqual(application.quit_calls, 1)
        self.assertEqual(
            controller.result().registration, GlobalHotkeyRegistrationState.ERROR
        )

    def test_refusal_callback_exception_is_contained_and_requests_exit(self) -> None:
        engine = FakeEngine([False])
        engine.raise_refusal = True
        controller, _, registrar, application = make_controller(engine=engine)
        self.assertFalse(controller.setup())
        self.assertEqual(registrar.register_calls, [])
        self.assertEqual(application.installed, [])
        self.assertEqual(application.quit_calls, 1)
        self.assertEqual(
            controller.result().registration, GlobalHotkeyRegistrationState.ERROR
        )

    def test_post_registration_recheck_failure_rolls_everything_back(self) -> None:
        engine = FakeEngine([True, False])
        controller, _, registrar, _ = make_controller(engine=engine)
        self.assertFalse(controller.setup())
        self.assertEqual(
            registrar.unregister_calls,
            [hotkeys._HOTKEY_ID_F7, hotkeys._HOTKEY_ID_F10,
             hotkeys._HOTKEY_ID_F9],
        )

    def test_native_filter_accepts_only_exact_generic_hotkeys_and_returns_false(self) -> None:
        controller, engine, _, application = make_controller()
        controller.setup()
        self.assertEqual(
            deliver(application, hotkeys._HOTKEY_ID_F9, VK_F9), (False, 0)
        )
        self.assertEqual(engine.emergency_calls, 1)
        for kwargs in (
            {"event_type": b"other"},
            {"message_type": 0x0100},
        ):
            deliver(application, hotkeys._HOTKEY_ID_F10, VK_F10, **kwargs)
        for name, modifier in (
            ("alt", 0x0001),
            ("control", 0x0002),
            ("shift", 0x0004),
            ("windows", 0x0008),
        ):
            with self.subTest(modifier=name):
                deliver(
                    application,
                    hotkeys._HOTKEY_ID_F10,
                    VK_F10,
                    modifiers=modifier,
                )
        deliver(application, 999, VK_F10)
        deliver(application, hotkeys._HOTKEY_ID_F10, VK_F7)
        self.assertEqual(application.quit_calls, 0)

    def test_native_filter_explicitly_rejects_dispatcher_messages(self) -> None:
        controller, engine, _, application = make_controller()
        controller.setup()
        self.assertEqual(
            deliver(
                application,
                hotkeys._HOTKEY_ID_F9,
                VK_F9,
                event_type=b"windows_dispatcher_MSG",
            ),
            (False, 0),
        )
        self.assertEqual(engine.emergency_calls, 0)

    def test_registration_norepeat_flag_is_rejected_as_a_message_modifier(self) -> None:
        controller, engine, _, application = make_controller()
        controller.setup()
        deliver(
            application,
            hotkeys._HOTKEY_ID_F9,
            VK_F9,
            modifiers=MOD_NOREPEAT,
        )
        self.assertEqual(engine.emergency_calls, 0)

    def test_malformed_unknown_stale_and_disarmed_messages_are_inert(self) -> None:
        generation = object()
        dispatched: list[object] = []
        event_filter = GlobalHotkeyNativeEventFilter(
            generation, lambda _, command: dispatched.append(command)
        )
        self.assertEqual(
            event_filter.nativeEventFilter(b"windows_generic_MSG", 0),
            (False, 0),
        )
        event_filter.disarm()
        message = wintypes.MSG()
        message.message = WM_HOTKEY
        message.wParam = hotkeys._HOTKEY_ID_F9
        message.lParam = VK_F9 << 16
        event_filter.nativeEventFilter(
            b"windows_generic_MSG", ctypes.addressof(message)
        )
        self.assertEqual(dispatched, [])

    @unittest.skipUnless(sys.platform == "win32", "Windows native boundary only")
    def test_windows_native_boundary_dispatches_one_posted_f24_message(self) -> None:
        application = QApplication.instance() or QApplication([])
        self.assertEqual(QThread.currentThread(), application.thread())

        test_id = max(hotkeys._EXPECTED) + 1
        vk_f24 = 0x87
        self.assertNotIn(test_id, hotkeys._EXPECTED)
        self.assertGreaterEqual(test_id, 0x0000)
        self.assertLessEqual(test_id, 0xBFFF)

        user32 = ctypes.WinDLL("user32", use_last_error=False)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=False)
        user32.RegisterHotKey.argtypes = [
            wintypes.HWND,
            ctypes.c_int,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        dispatched: list[str] = []

        class BoundaryFilter(GlobalHotkeyNativeEventFilter):
            def __init__(self, generation: object) -> None:
                super().__init__(
                    generation,
                    lambda _, command: dispatched.append(command.value),
                )
                self.matching_categories: list[bool] = []

            def nativeEventFilter(
                self, event_type: object, message: object
            ) -> tuple[bool, int]:
                before = len(dispatched)
                outcome = super().nativeEventFilter(event_type, message)
                if len(dispatched) != before:
                    self.matching_categories.append(
                        bytes(event_type) == b"windows_generic_MSG"
                    )
                return outcome

        event_filter = BoundaryFilter(object())
        registered = False
        installed = False
        unregister_calls = 0
        try:
            registered = bool(
                user32.RegisterHotKey(None, test_id, MOD_NOREPEAT, vk_f24)
            )
            if not registered:
                self.skipTest(
                    "Harmless native-boundary F24 registration was unavailable."
                )
            with patch.object(
                hotkeys,
                "_EXPECTED",
                {test_id: (vk_f24, hotkeys._Command.EMERGENCY_STOP)},
            ):
                application.installNativeEventFilter(event_filter)
                installed = True
                thread_id = int(kernel32.GetCurrentThreadId())
                self.assertTrue(
                    bool(
                        user32.PostThreadMessageW(
                            thread_id,
                            WM_HOTKEY,
                            test_id,
                            vk_f24 << 16,
                        )
                    ),
                    "Native-boundary message posting was unavailable.",
                )
                application.processEvents()
                self.assertEqual(dispatched, ["emergency-stop"])
                self.assertEqual(event_filter.matching_categories, [True])
        finally:
            try:
                event_filter.disarm()
                if installed:
                    application.removeNativeEventFilter(event_filter)
            finally:
                if registered:
                    unregister_calls += 1
                    self.assertTrue(
                        bool(user32.UnregisterHotKey(None, test_id)),
                        "Native-boundary cleanup could not confirm removal.",
                    )
                    self.assertEqual(unregister_calls, 1)

    def test_first_f7_unregisters_before_forwarding_and_queued_f7_is_inert(self) -> None:
        events: list[str] = []

        class OrderedRegistrar(FakeRegistrar):
            def unregister(self, hotkey_id: int) -> bool:
                events.append(f"unregister-{hotkey_id}")
                return super().unregister(hotkey_id)

        class OrderedEngine(FakeEngine):
            def request_global_inactive_combo(self) -> bool:
                events.append("arm")
                return super().request_global_inactive_combo()

        controller, engine, registrar, application = make_controller(
            engine=OrderedEngine(), registrar=OrderedRegistrar()
        )
        controller.setup()
        deliver(application, hotkeys._HOTKEY_ID_F7, VK_F7)
        deliver(application, hotkeys._HOTKEY_ID_F7, VK_F7)
        self.assertEqual(engine.arm_calls, 1)
        self.assertEqual(events[:2], [f"unregister-{hotkeys._HOTKEY_ID_F7}", "arm"])
        self.assertEqual(
            registrar.unregister_calls.count(hotkeys._HOTKEY_ID_F7), 1
        )

    def test_f7_unregistration_failure_refuses_without_forwarding_and_exits(self) -> None:
        registrar = FakeRegistrar()
        registrar.fail_unregister.add(hotkeys._HOTKEY_ID_F7)
        controller, engine, _, application = make_controller(registrar=registrar)
        controller.setup()
        deliver(application, hotkeys._HOTKEY_ID_F7, VK_F7)
        self.assertEqual(engine.arm_calls, 0)
        self.assertEqual(engine.refusals, [True])
        self.assertEqual(application.quit_calls, 1)
        self.assertEqual(
            registrar.unregister_calls,
            [hotkeys._HOTKEY_ID_F7, hotkeys._HOTKEY_ID_F10,
             hotkeys._HOTKEY_ID_F9],
        )

    def test_about_to_quit_defers_cleanup_to_application_owner(self) -> None:
        controller, engine, registrar, application = make_controller()
        controller.setup()
        controller.about_to_quit()
        controller.about_to_quit()
        self.assertEqual(engine.shutdown_calls, 0)
        self.assertEqual(registrar.unregister_calls, [])
        self.assertEqual(len(application.removed), 0)

    def test_native_callback_exceptions_fail_closed_without_escaping(self) -> None:
        cases = (
            (hotkeys._HOTKEY_ID_F7, VK_F7, "raise_arm"),
            (hotkeys._HOTKEY_ID_F9, VK_F9, "raise_emergency"),
        )
        for hotkey_id, virtual_key, failure in cases:
            with self.subTest(failure=failure):
                engine = FakeEngine()
                setattr(engine, failure, True)
                controller, _, registrar, application = make_controller(engine=engine)
                controller.setup()
                self.assertEqual(
                    deliver(application, hotkey_id, virtual_key), (False, 0)
                )
                self.assertEqual(
                    registrar.unregister_calls,
                    [hotkeys._HOTKEY_ID_F7, hotkeys._HOTKEY_ID_F10,
                     hotkeys._HOTKEY_ID_F9],
                )
                self.assertEqual(application.quit_calls, 1)
                self.assertEqual(engine.refusals, [True])
                self.assertEqual(
                    controller.result().registration,
                    GlobalHotkeyRegistrationState.ERROR,
                )

    def test_global_f9_dispatches_only_emergency_stop_and_f10_requests_quit(self) -> None:
        controller, engine, _, application = make_controller()
        controller.setup()
        deliver(application, hotkeys._HOTKEY_ID_F9, VK_F9)
        deliver(application, hotkeys._HOTKEY_ID_F10, VK_F10)
        self.assertEqual(engine.emergency_calls, 1)
        self.assertEqual(engine.arm_calls, 0)
        self.assertEqual(engine.shutdown_calls, 0)
        self.assertEqual(application.quit_calls, 1)

    def test_cleanup_is_reverse_once_and_stale_events_do_not_mutate_terminal_state(self) -> None:
        controller, _, registrar, application = make_controller()
        controller.setup()
        self.assertTrue(controller.cleanup())
        terminal = controller.result()
        self.assertTrue(controller.cleanup())
        deliver(application, hotkeys._HOTKEY_ID_F9, VK_F9)
        self.assertEqual(controller.result(), terminal)
        self.assertEqual(
            registrar.unregister_calls,
            [hotkeys._HOTKEY_ID_F7, hotkeys._HOTKEY_ID_F10,
             hotkeys._HOTKEY_ID_F9],
        )
        self.assertEqual(len(application.removed), 1)

    def test_cleanup_failure_disarms_continues_and_requests_exit(self) -> None:
        registrar = FakeRegistrar()
        registrar.fail_unregister.add(hotkeys._HOTKEY_ID_F10)
        application = FakeApplication()
        application.fail_remove = True
        controller, engine, _, _ = make_controller(
            registrar=registrar, application=application
        )
        controller.setup()
        self.assertFalse(controller.cleanup())
        self.assertEqual(
            registrar.unregister_calls,
            [hotkeys._HOTKEY_ID_F7, hotkeys._HOTKEY_ID_F10,
             hotkeys._HOTKEY_ID_F9],
        )
        self.assertEqual(application.quit_calls, 1)
        self.assertEqual(
            controller.result().registration, GlobalHotkeyRegistrationState.ERROR
        )
        deliver(application, hotkeys._HOTKEY_ID_F9, VK_F9)
        self.assertEqual(engine.emergency_calls, 0)

    def test_cleanup_requires_literal_true_from_every_unregister(self) -> None:
        class TruthyRegistrar(FakeRegistrar):
            def unregister(self, hotkey_id: int) -> bool:
                result = super().unregister(hotkey_id)
                if hotkey_id == hotkeys._HOTKEY_ID_F10:
                    return 1  # type: ignore[return-value]
                return result

        registrar = TruthyRegistrar()
        controller, _, _, application = make_controller(registrar=registrar)
        controller.setup()
        self.assertFalse(controller.cleanup())
        self.assertEqual(
            registrar.unregister_calls,
            [hotkeys._HOTKEY_ID_F7, hotkeys._HOTKEY_ID_F10,
             hotkeys._HOTKEY_ID_F9],
        )
        self.assertEqual(application.quit_calls, 1)

    def test_public_contract_contains_only_fixed_categories(self) -> None:
        self.assertEqual(
            [field.name for field in fields(GlobalHotkeyResult)],
            ["registration", "registration_reason", "trigger", "trigger_reason"],
        )
        text = repr(GlobalHotkeyResult.not_requested()).lower()
        for forbidden in (
            "pid", "hwnd", "generation", "message", "timestamp", "native id",
            "event history",
        ):
            self.assertNotIn(forbidden, text)

    def test_static_global_surface_contains_no_hook_input_polling_or_f8_api(self) -> None:
        source = Path(hotkeys.__file__).read_text(encoding="utf-8")
        for forbidden in (
            "SetWindowsHookEx",
            "GetAsyncKeyState",
            "RegisterRawInputDevices",
            "DirectInput",
            "XInput",
            "SendInput",
            "keybd_event",
            "PostMessage",
            "SendMessage",
            "GetLastError",
            "VK_F8",
            "ReadProcessMemory",
        ):
            self.assertNotIn(forbidden, source)
        for required in (
            "RegisterHotKey", "UnregisterHotKey", "WM_HOTKEY",
            "MOD_NOREPEAT", "QAbstractNativeEventFilter",
        ):
            self.assertIn(required, source)


class GlobalHotkeyCoordinatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = armed_tests.ArmedInactiveComboTests(methodName="runTest")
        self.fixture.setUp()

    def tearDown(self) -> None:
        self.fixture.tearDown()

    def _coordinator(self, **kwargs: object) -> tuple[object, ...]:
        return self.fixture._coordinator(global_hotkey_mode=True, **kwargs)

    def test_global_mode_rejects_local_arm_independently(self) -> None:
        coordinator, _, timer, _, reader, _, _ = self._coordinator()
        coordinator.ui_ready()
        self.assertFalse(coordinator.arm())
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.READY)
        self.assertEqual(timer.starts, [READY_WINDOW_MS])
        self.assertEqual(reader.calls, [])

    def test_registration_recheck_preserves_original_deadline_boundaries(self) -> None:
        for time_value, expected in (
            (READY_WINDOW_MS / 1000 - 0.001, True),
            (READY_WINDOW_MS / 1000, False),
            (READY_WINDOW_MS / 1000 + 0.001, False),
        ):
            with self.subTest(time=time_value):
                coordinator, clock, timer, _, reader, _, _ = self._coordinator()
                coordinator.ui_ready()
                clock.value = time_value
                self.assertEqual(coordinator.global_registration_ready(), expected)
                self.assertEqual(timer.starts, [READY_WINDOW_MS])
                self.assertEqual(reader.calls, [])

    def test_each_f7_foreground_refusal_is_terminal_with_zero_reads_or_cue(self) -> None:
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
                coordinator, _, timer, backend, reader, _, cue = self._coordinator(
                    foreground=foreground
                )
                coordinator.ui_ready()
                self.assertFalse(coordinator.global_arm())
                self.assertEqual(coordinator.result().state, ArmedInactiveComboState.REFUSED)
                self.assertEqual(timer.starts, [READY_WINDOW_MS])
                self.assertEqual(reader.calls, [])
                self.assertEqual(cue.calls, 0)
                self.assertEqual(backend.close_calls, 1)

    def test_accepted_f7_starts_one_existing_countdown_and_success_is_41_reads(self) -> None:
        coordinator, clock, timer, backend, reader, foreground, cue = self._coordinator()
        coordinator.ui_ready()
        self.assertTrue(coordinator.global_arm())
        self.assertFalse(coordinator.global_arm())
        self.assertEqual(timer.starts, [READY_WINDOW_MS, COUNTDOWN_MS])
        self.assertEqual(reader.calls, [])
        clock.value = COUNTDOWN_MS / 1000
        timer.fire()
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.COMPLETED)
        self.assertEqual(len(reader.calls), 41)
        self.assertEqual(len(foreground.calls), 3)
        self.assertEqual(cue.calls, 1)
        self.assertEqual(backend.close_calls, 1)
        self.assertEqual(reader.events[:4], ["foreground", "foreground", "cue", "pe"])
        self.assertEqual(reader.events[-1], "foreground")

    def test_global_f9_cancels_ready_and_countdown_with_zero_rpm(self) -> None:
        for countdown in (False, True):
            with self.subTest(countdown=countdown):
                coordinator, _, _, backend, reader, _, _ = self._coordinator()
                engine = CombatEngine(
                    BuildValidationMemoryService(armed_coordinator=coordinator),
                    DisabledInputService(),
                )
                application = FakeApplication()
                registrar = FakeRegistrar()
                controller = GlobalObservationHotkeyController(
                    application=application,
                    engine=engine,
                    registrar=registrar,
                    request_quit=application.quit,
                )
                engine.attach_global_hotkeys(controller)
                engine.armed_ui_ready()
                self.assertTrue(controller.setup())
                if countdown:
                    deliver(application, hotkeys._HOTKEY_ID_F7, VK_F7)
                    self.assertEqual(
                        registrar.unregister_calls, [hotkeys._HOTKEY_ID_F7]
                    )
                deliver(application, hotkeys._HOTKEY_ID_F9, VK_F9)
                self.assertEqual(
                    coordinator.result().state, ArmedInactiveComboState.CANCELLED
                )
                self.assertEqual(reader.calls, [])
                self.assertEqual(backend.close_calls, 1)
                self.assertEqual(engine.snapshot().automation.value, "Disabled")

    def test_expiry_refusal_error_and_completion_cleanup_registrations_once(self) -> None:
        for outcome in ("expiry", "refusal", "error", "completion"):
            with self.subTest(outcome=outcome):
                foreground = (
                    SyntheticForeground([refused(ForegroundGateReason.MISMATCH)])
                    if outcome == "refusal"
                    else None
                )
                coordinator, clock, timer, backend, reader, _, _ = self._coordinator(
                    foreground=foreground
                )
                engine = CombatEngine(
                    BuildValidationMemoryService(armed_coordinator=coordinator),
                    DisabledInputService(),
                )
                application = FakeApplication()
                registrar = FakeRegistrar()
                controller = GlobalObservationHotkeyController(
                    application=application,
                    engine=engine,
                    registrar=registrar,
                    request_quit=application.quit,
                )
                engine.attach_global_hotkeys(controller)
                engine.armed_ui_ready()
                controller.setup()
                if outcome == "expiry":
                    clock.value = READY_WINDOW_MS / 1000
                    timer.fire()
                elif outcome == "refusal":
                    deliver(application, hotkeys._HOTKEY_ID_F7, VK_F7)
                elif outcome == "error":
                    coordinator.refuse_global_hotkeys(error=True)
                else:
                    deliver(application, hotkeys._HOTKEY_ID_F7, VK_F7)
                    clock.value = COUNTDOWN_MS / 1000
                    timer.fire()
                    self.assertEqual(len(reader.calls), 41)
                self.assertEqual(
                    registrar.unregister_calls,
                    [hotkeys._HOTKEY_ID_F7, hotkeys._HOTKEY_ID_F10,
                     hotkeys._HOTKEY_ID_F9],
                )
                self.assertEqual(len(application.removed), 1)
                self.assertEqual(backend.close_calls, 1)
                if outcome != "completion":
                    self.assertEqual(reader.calls, [])

    def test_global_f10_uses_orderly_shutdown_and_closes_once(self) -> None:
        coordinator, _, _, backend, reader, _, _ = self._coordinator()
        engine = CombatEngine(
            BuildValidationMemoryService(armed_coordinator=coordinator),
            DisabledInputService(),
        )
        application = FakeApplication()
        registrar = FakeRegistrar()
        controller = GlobalObservationHotkeyController(
            application=application,
            engine=engine,
            registrar=registrar,
            request_quit=engine.shutdown,
        )
        engine.attach_global_hotkeys(controller)
        engine.armed_ui_ready()
        controller.setup()
        deliver(application, hotkeys._HOTKEY_ID_F10, VK_F10)
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.CANCELLED)
        self.assertEqual(reader.calls, [])
        self.assertEqual(backend.close_calls, 1)
        self.assertEqual(len(application.removed), 1)

    def test_cleanup_failure_forces_error_closes_once_and_stale_f7_is_inert(self) -> None:
        coordinator, _, _, backend, reader, _, _ = self._coordinator()
        engine = CombatEngine(
            BuildValidationMemoryService(armed_coordinator=coordinator),
            DisabledInputService(),
        )
        application = FakeApplication()
        registrar = FakeRegistrar()
        registrar.fail_unregister.add(hotkeys._HOTKEY_ID_F10)
        controller = GlobalObservationHotkeyController(
            application=application,
            engine=engine,
            registrar=registrar,
            request_quit=application.quit,
        )
        engine.attach_global_hotkeys(controller)
        engine.armed_ui_ready()
        controller.setup()
        deliver(application, hotkeys._HOTKEY_ID_F9, VK_F9)
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.ERROR)
        deliver(application, hotkeys._HOTKEY_ID_F7, VK_F7)
        self.assertEqual(reader.calls, [])
        self.assertEqual(backend.close_calls, 1)
        self.assertEqual(application.quit_calls, 1)

    def test_f7_unregistration_failure_closes_real_coordinator_with_zero_reads(self) -> None:
        coordinator, _, timer, backend, reader, _, cue = self._coordinator()
        engine = CombatEngine(
            BuildValidationMemoryService(armed_coordinator=coordinator),
            DisabledInputService(),
        )
        application = FakeApplication()
        registrar = FakeRegistrar()
        registrar.fail_unregister.add(hotkeys._HOTKEY_ID_F7)
        controller = GlobalObservationHotkeyController(
            application=application,
            engine=engine,
            registrar=registrar,
            request_quit=application.quit,
        )
        engine.attach_global_hotkeys(controller)
        engine.armed_ui_ready()
        controller.setup()
        deliver(application, hotkeys._HOTKEY_ID_F7, VK_F7)
        self.assertEqual(coordinator.result().state, ArmedInactiveComboState.ERROR)
        self.assertEqual(timer.starts, [READY_WINDOW_MS])
        self.assertEqual(reader.calls, [])
        self.assertEqual(cue.calls, 0)
        self.assertEqual(backend.close_calls, 1)

    def test_global_ui_hides_local_arm_and_exposes_only_categorical_guidance(self) -> None:
        qt_application = QApplication.instance() or QApplication([])
        coordinator, _, _, _, _, _, _ = self._coordinator()
        engine = CombatEngine(
            BuildValidationMemoryService(armed_coordinator=coordinator),
            DisabledInputService(),
        )
        application = FakeApplication()
        registrar = FakeRegistrar()
        controller = GlobalObservationHotkeyController(
            application=application,
            engine=engine,
            registrar=registrar,
            request_quit=application.quit,
        )
        engine.attach_global_hotkeys(controller)
        window = MainWindow(engine)
        window.show()
        qt_application.processEvents()
        try:
            self.assertFalse(window._arm_button.isVisible())
            guidance = window._global_instructions.text()
            self.assertIn("manually press E", guidance)
            self.assertIn("F7", guidance)
            public_text = window._global_hotkey_value.text().lower()
            for forbidden in (
                "pid", "hwnd", "generation", "message", "timestamp",
                "native error", "event history",
            ):
                self.assertNotIn(forbidden, public_text)
        finally:
            window.close()
            self.assertEqual(
                registrar.unregister_calls,
                [hotkeys._HOTKEY_ID_F7, hotkeys._HOTKEY_ID_F10,
                 hotkeys._HOTKEY_ID_F9],
            )


class GlobalHotkeyCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = [
            "--build-profile", "build.json", "--verify-read-path",
            "--observation-profile", "active.json",
            "--combo-verifier-profile", "combo.json",
            "--combo-signal-candidate-profile", "signal.json",
            "--arm-inactive-combo-signal-candidates",
            "--inactive-party-slot", "2",
        ]

    def test_flag_requires_complete_armed_mode(self) -> None:
        args = parse_args(self.base + ["--global-observation-hotkey"])
        self.assertTrue(args.global_observation_hotkey)
        for option in (
            "--build-profile",
            "--verify-read-path",
            "--observation-profile",
            "--combo-verifier-profile",
            "--combo-signal-candidate-profile",
            "--arm-inactive-combo-signal-candidates",
            "--inactive-party-slot",
        ):
            command = list(self.base)
            index = command.index(option)
            width = 1 if option in {
                "--verify-read-path", "--arm-inactive-combo-signal-candidates"
            } else 2
            del command[index:index + width]
            with self.subTest(missing=option), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(command + ["--global-observation-hotkey"])
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["--global-observation-hotkey"])

    def test_global_mode_is_mutually_exclusive_with_every_immediate_mode(self) -> None:
        for mode in (
            "--observe-active-slot",
            "--observe-target-lock",
            "--verify-active-combo-component",
            "--observe-combo-signal-candidates",
            "--observe-inactive-combo-signal-candidates",
        ):
            with self.subTest(mode=mode), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(self.base + ["--global-observation-hotkey", mode])

    def test_default_and_local_armed_builds_do_not_touch_hotkey_dependencies(self) -> None:
        class ExplodingRegistrar:
            @property
            def supported(self) -> bool:
                raise AssertionError("ordinary startup created a hotkey dependency")

        engine = build_engine(hotkey_registrar=ExplodingRegistrar())
        self.assertEqual(
            engine.snapshot().global_hotkeys.registration,
            GlobalHotkeyRegistrationState.NOT_REQUESTED,
        )
        engine.shutdown()

        fixture = armed_tests.ArmedInactiveComboTests(methodName="runTest")
        fixture.setUp()
        try:
            timer_factory = armed_tests.FakeTimerFactory()
            local_engine = build_leased_engine(
                fixture.paths["build"],
                verify_read_path_requested=True,
                observation_profile=fixture.paths["active"],
                combo_verifier_profile=fixture.paths["combo"],
                combo_signal_candidate_profile=fixture.paths["signal"],
                inactive_party_slot=2,
                arm_inactive_combo_signal_candidates_requested=True,
                locator=armed_tests.SyntheticLocator(fixture._identity()),
                handle_backend=armed_tests.SyntheticBackend(),
                timer_factory=timer_factory,
                foreground_service=armed_tests.SyntheticForeground(),
                cue_service=armed_tests.SyntheticCue(),
                hotkey_registrar=ExplodingRegistrar(),
            )
            self.assertEqual(
                local_engine.snapshot().global_hotkeys.registration,
                GlobalHotkeyRegistrationState.NOT_REQUESTED,
            )
            local_engine.shutdown()
        finally:
            fixture.tearDown()

    def test_global_dependency_construction_exception_fails_closed(self) -> None:
        fixture = armed_tests.ArmedInactiveComboTests(methodName="runTest")
        fixture.setUp()
        try:
            backend = armed_tests.SyntheticBackend()
            with (
                patch(
                    "dragonsword_accessibility.app.WindowsGlobalHotkeyRegistrar",
                    side_effect=RuntimeError("private native dependency failure"),
                ),
                self.assertRaises(RuntimeError),
            ):
                build_leased_engine(
                    fixture.paths["build"],
                    verify_read_path_requested=True,
                    observation_profile=fixture.paths["active"],
                    combo_verifier_profile=fixture.paths["combo"],
                    combo_signal_candidate_profile=fixture.paths["signal"],
                    inactive_party_slot=2,
                    arm_inactive_combo_signal_candidates_requested=True,
                    global_observation_hotkey_requested=True,
                    locator=armed_tests.SyntheticLocator(fixture._identity()),
                    handle_backend=backend,
                    timer_factory=armed_tests.FakeTimerFactory(),
                    foreground_service=armed_tests.SyntheticForeground(),
                    cue_service=armed_tests.SyntheticCue(),
                    native_event_application=FakeApplication(),
                )
            self.assertEqual(backend.close_calls, 1)
        finally:
            fixture.tearDown()


if __name__ == "__main__":
    unittest.main()
