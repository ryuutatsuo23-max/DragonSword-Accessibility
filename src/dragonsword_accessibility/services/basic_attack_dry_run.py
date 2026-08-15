"""Explicit proposal-only BASIC_ATTACK dry run and global safety controls."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from enum import Enum
from typing import Callable, Protocol

from PySide6.QtCore import QAbstractNativeEventFilter, QThread

from dragonsword_accessibility.models import (
    BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS,
    BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING,
    BasicAttackAssistPolicy,
    BasicAttackDryRunPolicy,
    BasicAttackPolicy,
    GlobalHotkeyReason,
    GlobalHotkeyRegistrationState,
    GlobalHotkeyResult,
    GlobalHotkeyTriggerState,
)
from dragonsword_accessibility.services.global_hotkeys import (
    HotkeyRegistrar,
    MOD_NOREPEAT,
    NativeEventApplication,
    WM_HOTKEY,
)


APPROVED_BASIC_ATTACK_DRY_RUN_POLICY = BasicAttackDryRunPolicy(
    decision_policy=BasicAttackPolicy(
        accepted=True,
        policy_generation=1,
        target_maximum_age_ns=250_000_000,
        foreground_maximum_age_ns=250_000_000,
        proposal_maximum_age_ns=100_000_000,
    ),
    decision_interval_ns=1_000_000_000,
    maximum_proposal_count=120,
)


APPROVED_BASIC_ATTACK_ASSIST_POLICY = BasicAttackAssistPolicy(
    decision_policy=BasicAttackPolicy(
        accepted=True,
        policy_generation=2,
        target_maximum_age_ns=250_000_000,
        foreground_maximum_age_ns=250_000_000,
        proposal_maximum_age_ns=100_000_000,
    ),
    action_interval_ns=BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS * 1_000_000,
    maximum_action_count=BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING,
    maximum_enabled_duration_ns=120_000_000_000,
)

VK_F8 = 0x77
VK_F9 = 0x78
VK_F10 = 0x79

_HOTKEY_ID_F9 = 0x0000
_HOTKEY_ID_F10 = 0x0001
_HOTKEY_ID_F8 = 0x0002


class _Command(Enum):
    TOGGLE = "toggle"
    EMERGENCY_STOP = "emergency-stop"
    QUIT = "quit"


_EXPECTED = {
    _HOTKEY_ID_F9: (VK_F9, _Command.EMERGENCY_STOP),
    _HOTKEY_ID_F10: (VK_F10, _Command.QUIT),
    _HOTKEY_ID_F8: (VK_F8, _Command.TOGGLE),
}


class BasicAttackDryRunEngine(Protocol):
    def dry_run_hotkey_registration_ready(self) -> bool: ...

    def dry_run_hotkeys_registered(self) -> bool: ...

    def dry_run_hotkeys_refused(self, *, error: bool) -> None: ...

    def request_automation_toggle(self) -> bool: ...

    def emergency_stop(self) -> None: ...

    def request_quit(self) -> bool: ...


class _DryRunNativeEventFilter(QAbstractNativeEventFilter):
    """Translate only the exact unmodified F9/F10/F8 registrations."""

    def __init__(
        self,
        generation: object,
        dispatch: Callable[[object, _Command], None],
    ) -> None:
        super().__init__()
        self._generation: object | None = generation
        self._dispatch = dispatch

    def disarm(self) -> None:
        self._generation = None

    def nativeEventFilter(self, event_type: object, message: object) -> tuple[bool, int]:
        generation = self._generation
        if generation is None:
            return False, 0
        try:
            if bytes(event_type) != b"windows_generic_MSG":
                return False, 0
            address = int(message)
            if address <= 0:
                return False, 0
            native_message = ctypes.cast(address, ctypes.POINTER(wintypes.MSG)).contents
            if int(native_message.message) != WM_HOTKEY:
                return False, 0
            hotkey_id = int(native_message.wParam)
            packed = int(native_message.lParam)
            modifiers = packed & 0xFFFF
            virtual_key = (packed >> 16) & 0xFFFF
        except Exception:
            return False, 0
        expected = _EXPECTED.get(hotkey_id)
        if expected is None or modifiers != 0 or virtual_key != expected[0]:
            return False, 0
        self._dispatch(generation, expected[1])
        return False, 0


class GlobalBasicAttackDryRunHotkeyController:
    """Own one dry-run-only F9, F10, F8 global control generation."""

    def __init__(
        self,
        *,
        application: NativeEventApplication,
        engine: BasicAttackDryRunEngine,
        registrar: HotkeyRegistrar,
        request_emergency_cleanup: Callable[[], None],
        request_quit_cleanup: Callable[[], None],
    ) -> None:
        self._application = application
        self._engine = engine
        self._registrar = registrar
        self._request_emergency_cleanup = request_emergency_cleanup
        self._request_quit_cleanup = request_quit_cleanup
        self._generation: object | None = object()
        self._filter = _DryRunNativeEventFilter(self._generation, self._dispatch)
        self._filter_installed = False
        self._registered: set[int] = set()
        self._setup_attempted = False
        self._cleanup_done = False
        self._cleanup_failed = False
        self._terminal_requested = False
        self._registration = GlobalHotkeyRegistrationState.REQUESTED
        self._registration_reason = GlobalHotkeyReason.REQUESTED
        self._trigger = GlobalHotkeyTriggerState.WAITING
        self._trigger_reason = GlobalHotkeyReason.WAITING

    def result(self) -> GlobalHotkeyResult:
        return GlobalHotkeyResult(
            self._registration,
            self._registration_reason,
            self._trigger,
            self._trigger_reason,
        )

    def setup(self) -> bool:
        if self._setup_attempted or self._generation is None:
            return False
        self._setup_attempted = True
        try:
            if self._engine.dry_run_hotkey_registration_ready() is not True:
                self._fail_registration(error=False)
                return False
            if self._registrar.supported is not True:
                self._fail_registration(error=False)
                return False
            if QThread.currentThread() != self._application.thread():
                raise RuntimeError("Dry-run global controls require the Qt main thread.")
            self._application.installNativeEventFilter(self._filter)
            self._filter_installed = True
            for hotkey_id, virtual_key in (
                (_HOTKEY_ID_F9, VK_F9),
                (_HOTKEY_ID_F10, VK_F10),
                (_HOTKEY_ID_F8, VK_F8),
            ):
                if self._registrar.register(hotkey_id, virtual_key) is not True:
                    self._fail_registration(error=False)
                    return False
                self._registered.add(hotkey_id)
            if self._engine.dry_run_hotkey_registration_ready() is not True:
                self._fail_registration(error=False)
                return False
            if self._engine.dry_run_hotkeys_registered() is not True:
                self._fail_registration(error=True)
                return False
        except Exception:
            self._fail_registration(error=True)
            return False
        self._registration = GlobalHotkeyRegistrationState.REGISTERED
        self._registration_reason = GlobalHotkeyReason.REGISTERED
        return True

    def cleanup(self) -> bool:
        if self._cleanup_done:
            return not self._cleanup_failed
        self._cleanup_done = True
        self._generation = None
        self._filter.disarm()
        cleanup_ok = True
        for hotkey_id in (_HOTKEY_ID_F8, _HOTKEY_ID_F10, _HOTKEY_ID_F9):
            if hotkey_id not in self._registered:
                continue
            self._registered.remove(hotkey_id)
            try:
                cleanup_ok = (
                    self._registrar.unregister(hotkey_id) is True
                ) and cleanup_ok
            except Exception:
                cleanup_ok = False
        if self._filter_installed:
            self._filter_installed = False
            try:
                self._application.removeNativeEventFilter(self._filter)
            except Exception:
                cleanup_ok = False
        self._cleanup_failed = not cleanup_ok
        if self._trigger is GlobalHotkeyTriggerState.WAITING:
            self._trigger = GlobalHotkeyTriggerState.CONSUMED
            self._trigger_reason = GlobalHotkeyReason.CONSUMED
        if not cleanup_ok:
            self._registration = GlobalHotkeyRegistrationState.ERROR
            self._registration_reason = GlobalHotkeyReason.CLEANUP_ERROR
        return cleanup_ok

    def _dispatch(self, generation: object, command: _Command) -> None:
        if generation is not self._generation or self._cleanup_done:
            return
        try:
            if command is _Command.TOGGLE:
                accepted = self._engine.request_automation_toggle()
                self._trigger = (
                    GlobalHotkeyTriggerState.ACCEPTED
                    if accepted
                    else GlobalHotkeyTriggerState.REFUSED
                )
                self._trigger_reason = (
                    GlobalHotkeyReason.ACCEPTED
                    if accepted
                    else GlobalHotkeyReason.TRIGGER_REFUSED
                )
                return
            if self._terminal_requested:
                return
            self._terminal_requested = True
            if command is _Command.EMERGENCY_STOP:
                self._engine.emergency_stop()
                cleanup_ok = self.cleanup()
                self._request_emergency_cleanup()
            else:
                self._engine.request_quit()
                cleanup_ok = self.cleanup()
                self._request_quit_cleanup()
            if not cleanup_ok:
                self._engine.dry_run_hotkeys_refused(error=True)
        except Exception:
            self.cleanup()
            self._engine.dry_run_hotkeys_refused(error=True)
            self._request_quit_cleanup()

    def _fail_registration(self, *, error: bool) -> None:
        cleanup_ok = self.cleanup()
        actual_error = error or not cleanup_ok
        self._registration = (
            GlobalHotkeyRegistrationState.ERROR
            if actual_error
            else GlobalHotkeyRegistrationState.REFUSED
        )
        self._registration_reason = (
            GlobalHotkeyReason.CLEANUP_ERROR
            if not cleanup_ok
            else (
                GlobalHotkeyReason.REGISTRATION_ERROR
                if actual_error
                else GlobalHotkeyReason.REGISTRATION_REFUSED
            )
        )
        self._trigger = GlobalHotkeyTriggerState.REFUSED
        self._trigger_reason = GlobalHotkeyReason.TRIGGER_REFUSED
        try:
            self._engine.dry_run_hotkeys_refused(error=actual_error)
        finally:
            self._request_quit_cleanup()
