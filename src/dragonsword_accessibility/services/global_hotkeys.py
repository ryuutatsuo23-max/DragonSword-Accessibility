"""Explicit one-generation Windows global hotkeys for observation-only 3E-D-B."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from enum import Enum
import sys
from typing import Callable, Protocol

from PySide6.QtCore import QAbstractNativeEventFilter, QThread

from dragonsword_accessibility.models import (
    GlobalHotkeyReason,
    GlobalHotkeyRegistrationState,
    GlobalHotkeyResult,
    GlobalHotkeyTriggerState,
)


WM_HOTKEY = 0x0312
MOD_NOREPEAT = 0x4000
VK_F7 = 0x76
VK_F9 = 0x78
VK_F10 = 0x79

_HOTKEY_ID_F9 = 0x0000
_HOTKEY_ID_F10 = 0x0001
_HOTKEY_ID_F7 = 0x0002


class _Command(Enum):
    OBSERVE = "observe"
    EMERGENCY_STOP = "emergency-stop"
    QUIT = "quit"


_EXPECTED = {
    _HOTKEY_ID_F7: (VK_F7, _Command.OBSERVE),
    _HOTKEY_ID_F9: (VK_F9, _Command.EMERGENCY_STOP),
    _HOTKEY_ID_F10: (VK_F10, _Command.QUIT),
}


class HotkeyRegistrar(Protocol):
    @property
    def supported(self) -> bool: ...

    def register(self, hotkey_id: int, virtual_key: int) -> bool: ...

    def unregister(self, hotkey_id: int) -> bool: ...


class NativeEventApplication(Protocol):
    def installNativeEventFilter(self, event_filter: object) -> None: ...

    def removeNativeEventFilter(self, event_filter: object) -> None: ...

    def thread(self) -> object: ...


class GlobalHotkeyEngine(Protocol):
    def request_global_inactive_combo(self) -> bool: ...

    def global_hotkey_registration_ready(self) -> bool: ...

    def global_hotkey_refused(self, *, error: bool) -> None: ...

    def emergency_stop(self) -> None: ...

class WindowsGlobalHotkeyRegistrar:
    """Narrow RegisterHotKey/UnregisterHotKey binding with sanitized results."""

    def __init__(self, *, platform: str | None = None, api: object | None = None) -> None:
        self._supported = (platform or sys.platform) == "win32"
        self._api = api
        if self._supported and self._api is None:
            user32 = ctypes.WinDLL("user32", use_last_error=False)
            user32.RegisterHotKey.argtypes = [
                wintypes.HWND,
                ctypes.c_int,
                wintypes.UINT,
                wintypes.UINT,
            ]
            user32.RegisterHotKey.restype = wintypes.BOOL
            user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.UnregisterHotKey.restype = wintypes.BOOL
            self._api = user32

    @property
    def supported(self) -> bool:
        return self._supported and self._api is not None

    def register(self, hotkey_id: int, virtual_key: int) -> bool:
        if not self.supported:
            return False
        return bool(
            self._api.RegisterHotKey(None, hotkey_id, MOD_NOREPEAT, virtual_key)
        )

    def unregister(self, hotkey_id: int) -> bool:
        if not self.supported:
            return False
        return bool(self._api.UnregisterHotKey(None, hotkey_id))


class GlobalHotkeyNativeEventFilter(QAbstractNativeEventFilter):
    """Translate only recognized WM_HOTKEY messages into fixed commands."""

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
            native_message = ctypes.cast(
                address, ctypes.POINTER(wintypes.MSG)
            ).contents
            if int(native_message.message) != WM_HOTKEY:
                return False, 0
            hotkey_id = int(native_message.wParam)
            packed = int(native_message.lParam)
            modifiers = packed & 0xFFFF
            virtual_key = (packed >> 16) & 0xFFFF
        except Exception:
            return False, 0
        expected = _EXPECTED.get(hotkey_id)
        if (
            expected is None
            or modifiers != 0
            or virtual_key != expected[0]
        ):
            return False, 0
        self._dispatch(generation, expected[1])
        return False, 0


class GlobalObservationHotkeyController:
    """Own exactly one private generation and its fixed global registrations."""

    def __init__(
        self,
        *,
        application: NativeEventApplication,
        engine: GlobalHotkeyEngine,
        registrar: HotkeyRegistrar,
        request_quit: Callable[[], None],
    ) -> None:
        self._application = application
        self._engine = engine
        self._registrar = registrar
        self._request_quit = request_quit
        self._generation: object | None = object()
        self._filter = GlobalHotkeyNativeEventFilter(
            self._generation, self._dispatch
        )
        self._filter_installed = False
        self._registered: set[int] = set()
        self._setup_attempted = False
        self._cleanup_done = False
        self._cleanup_failed = False
        self._f7_consumed = False
        self._exit_requested = False
        self._about_to_quit_handled = False
        self._listeners: list[Callable[[], None]] = []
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

    def add_state_listener(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def setup(self) -> bool:
        if self._setup_attempted or self._generation is None:
            return False
        self._setup_attempted = True
        try:
            ready = self._engine.global_hotkey_registration_ready()
        except Exception:
            self._registration_failed(
                GlobalHotkeyReason.REGISTRATION_ERROR, error=True
            )
            return False
        if not ready:
            self._registration_failed(
                GlobalHotkeyReason.REGISTRATION_REFUSED, error=False
            )
            return False
        try:
            supported = self._registrar.supported
        except Exception:
            self._registration_failed(
                GlobalHotkeyReason.REGISTRATION_ERROR, error=True
            )
            return False
        if not supported:
            self._registration_failed(GlobalHotkeyReason.UNSUPPORTED, error=False)
            return False
        try:
            if QThread.currentThread() != self._application.thread():
                raise RuntimeError("Global hotkeys require the Qt main thread.")
            self._filter_installed = True
            self._application.installNativeEventFilter(self._filter)
        except Exception:
            self._registration_failed(GlobalHotkeyReason.FILTER_REFUSED, error=True)
            return False
        for hotkey_id, virtual_key in (
            (_HOTKEY_ID_F9, VK_F9),
            (_HOTKEY_ID_F10, VK_F10),
            (_HOTKEY_ID_F7, VK_F7),
        ):
            try:
                accepted = self._registrar.register(hotkey_id, virtual_key)
            except Exception:
                self._registration_failed(
                    GlobalHotkeyReason.REGISTRATION_ERROR, error=True
                )
                return False
            if not accepted:
                self._registration_failed(
                    GlobalHotkeyReason.REGISTRATION_REFUSED, error=False
                )
                return False
            self._registered.add(hotkey_id)
        self._registration = GlobalHotkeyRegistrationState.REGISTERED
        self._registration_reason = GlobalHotkeyReason.REGISTERED
        try:
            ready = self._engine.global_hotkey_registration_ready()
        except Exception:
            self._registration_failed(
                GlobalHotkeyReason.REGISTRATION_ERROR, error=True
            )
            return False
        if not ready:
            cleanup_ok = self.cleanup()
            refusal_ok = self._refuse_engine(error=not cleanup_ok)
            if cleanup_ok and refusal_ok:
                self._registration = GlobalHotkeyRegistrationState.REFUSED
                self._registration_reason = GlobalHotkeyReason.REGISTRATION_REFUSED
            elif not refusal_ok:
                self._registration = GlobalHotkeyRegistrationState.ERROR
                self._registration_reason = GlobalHotkeyReason.REGISTRATION_ERROR
                self._request_orderly_exit()
            self._trigger = GlobalHotkeyTriggerState.REFUSED
            self._trigger_reason = GlobalHotkeyReason.TRIGGER_REFUSED
            self._notify()
            return False
        self._notify()
        return True

    def cleanup(self) -> bool:
        if self._cleanup_done:
            return not self._cleanup_failed
        self._cleanup_done = True
        self._disarm()
        cleanup_ok = True
        for hotkey_id in (_HOTKEY_ID_F7, _HOTKEY_ID_F10, _HOTKEY_ID_F9):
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
        if self._trigger in {
            GlobalHotkeyTriggerState.WAITING,
            GlobalHotkeyTriggerState.ACCEPTED,
        }:
            self._trigger = GlobalHotkeyTriggerState.CONSUMED
            self._trigger_reason = GlobalHotkeyReason.CONSUMED
        if not cleanup_ok:
            self._registration = GlobalHotkeyRegistrationState.ERROR
            self._registration_reason = GlobalHotkeyReason.CLEANUP_ERROR
            self._request_orderly_exit()
        self._notify()
        return cleanup_ok

    def about_to_quit(self) -> None:
        """Record the signal only; the application owner performs cleanup."""

        if self._about_to_quit_handled:
            return
        self._about_to_quit_handled = True

    def _dispatch(self, generation: object, command: _Command) -> None:
        if generation is not self._generation or self._cleanup_done:
            return
        try:
            if command is _Command.OBSERVE:
                self._dispatch_f7()
            elif command is _Command.EMERGENCY_STOP:
                self._engine.emergency_stop()
            elif command is _Command.QUIT:
                self._request_orderly_exit()
        except Exception:
            self._callback_failed()

    def _dispatch_f7(self) -> None:
        if self._f7_consumed or _HOTKEY_ID_F7 not in self._registered:
            return
        self._f7_consumed = True
        self._registered.remove(_HOTKEY_ID_F7)
        try:
            unregistered = self._registrar.unregister(_HOTKEY_ID_F7)
        except Exception:
            unregistered = False
        if not unregistered:
            self.cleanup()
            self._registration = GlobalHotkeyRegistrationState.ERROR
            self._registration_reason = GlobalHotkeyReason.CLEANUP_ERROR
            self._trigger = GlobalHotkeyTriggerState.REFUSED
            self._trigger_reason = GlobalHotkeyReason.TRIGGER_REFUSED
            self._refuse_engine(error=True)
            self._request_orderly_exit()
            return
        try:
            accepted = self._engine.request_global_inactive_combo()
        except Exception:
            self._callback_failed()
            return
        if accepted:
            self._trigger = GlobalHotkeyTriggerState.ACCEPTED
            self._trigger_reason = GlobalHotkeyReason.ACCEPTED
            self._notify()
            return
        self._trigger = GlobalHotkeyTriggerState.REFUSED
        self._trigger_reason = GlobalHotkeyReason.TRIGGER_REFUSED
        self.cleanup()

    def _callback_failed(self) -> None:
        cleanup_ok = self.cleanup()
        self._registration = GlobalHotkeyRegistrationState.ERROR
        self._registration_reason = (
            GlobalHotkeyReason.REGISTRATION_ERROR
            if cleanup_ok
            else GlobalHotkeyReason.CLEANUP_ERROR
        )
        self._trigger = GlobalHotkeyTriggerState.REFUSED
        self._trigger_reason = GlobalHotkeyReason.TRIGGER_REFUSED
        self._refuse_engine(error=True)
        self._request_orderly_exit()
        self._notify()

    def _registration_failed(self, reason: GlobalHotkeyReason, *, error: bool) -> None:
        cleanup_ok = self.cleanup()
        actual_error = error or not cleanup_ok
        self._registration = (
            GlobalHotkeyRegistrationState.ERROR
            if actual_error
            else GlobalHotkeyRegistrationState.REFUSED
        )
        self._registration_reason = (
            GlobalHotkeyReason.CLEANUP_ERROR if not cleanup_ok else reason
        )
        self._trigger = GlobalHotkeyTriggerState.REFUSED
        self._trigger_reason = GlobalHotkeyReason.TRIGGER_REFUSED
        refusal_ok = self._refuse_engine(error=actual_error)
        if not refusal_ok:
            self._registration = GlobalHotkeyRegistrationState.ERROR
            self._registration_reason = GlobalHotkeyReason.REGISTRATION_ERROR
        if actual_error or not refusal_ok:
            self._request_orderly_exit()
        self._notify()

    def _refuse_engine(self, *, error: bool) -> bool:
        try:
            self._engine.global_hotkey_refused(error=error)
        except Exception:
            return False
        return True

    def _disarm(self) -> None:
        self._generation = None
        self._filter.disarm()

    def _request_orderly_exit(self) -> None:
        if self._exit_requested:
            return
        self._exit_requested = True
        try:
            self._request_quit()
        except Exception:
            return

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception:
                continue
