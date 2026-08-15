"""Narrow output-only cue and foreground-PID services for armed diagnostics."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from enum import Enum
import sys
from typing import Protocol

from dragonsword_accessibility.models import ForegroundGateReason


class ForegroundCheckStatus(str, Enum):
    MATCHED = "Matched"
    REFUSED = "Refused"


@dataclass(frozen=True)
class ForegroundCheckResult:
    status: ForegroundCheckStatus
    reason: ForegroundGateReason

    @property
    def matched(self) -> bool:
        return self.status is ForegroundCheckStatus.MATCHED


class ForegroundIdentityService(Protocol):
    def check(self, expected_process_id: int) -> ForegroundCheckResult: ...


class WindowsForegroundIdentityService:
    """Compare only GetForegroundWindow's process ID with the validated PID."""

    def __init__(self, *, platform: str | None = None, api: object | None = None) -> None:
        self._supported = (platform or sys.platform) == "win32"
        self._api = api
        if self._supported and self._api is None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetForegroundWindow.argtypes = []
            user32.GetForegroundWindow.restype = wintypes.HWND
            user32.GetWindowThreadProcessId.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(wintypes.DWORD),
            ]
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            self._api = user32

    def check(self, expected_process_id: int) -> ForegroundCheckResult:
        if not self._supported or self._api is None:
            return _refused(ForegroundGateReason.UNSUPPORTED_OS)
        if (
            isinstance(expected_process_id, bool)
            or not isinstance(expected_process_id, int)
            or expected_process_id <= 0
        ):
            return _refused(ForegroundGateReason.UNEXPECTED_FAILURE)
        try:
            window = self._api.GetForegroundWindow()
            if not window:
                return _refused(ForegroundGateReason.NULL_WINDOW)
            process_id = wintypes.DWORD(0)
            ctypes.set_last_error(0)
            thread_id = self._api.GetWindowThreadProcessId(
                window, ctypes.byref(process_id)
            )
            if not thread_id:
                return _refused(ForegroundGateReason.API_FAILURE)
            if process_id.value == 0:
                return _refused(ForegroundGateReason.ZERO_PROCESS)
            if process_id.value != expected_process_id:
                return _refused(ForegroundGateReason.MISMATCH)
            return ForegroundCheckResult(
                ForegroundCheckStatus.MATCHED,
                ForegroundGateReason.MATCHED,
            )
        except OSError:
            return _refused(ForegroundGateReason.API_FAILURE)
        except Exception:
            return _refused(ForegroundGateReason.UNEXPECTED_FAILURE)


def _refused(reason: ForegroundGateReason) -> ForegroundCheckResult:
    return ForegroundCheckResult(ForegroundCheckStatus.REFUSED, reason)


class CueEmissionStatus(str, Enum):
    EMITTED = "Emitted"
    FAILED = "Failed"


@dataclass(frozen=True)
class CueEmissionResult:
    status: CueEmissionStatus

    @property
    def emitted(self) -> bool:
        return self.status is CueEmissionStatus.EMITTED


class AudibleCueService(Protocol):
    def emit(self) -> CueEmissionResult: ...


class WindowsAudibleCueService:
    """Emit one synchronous 880 Hz, 100 ms system tone and no input."""

    def __init__(self, *, platform: str | None = None) -> None:
        self._supported = (platform or sys.platform) == "win32"

    def emit(self) -> CueEmissionResult:
        if not self._supported:
            return CueEmissionResult(CueEmissionStatus.FAILED)
        try:
            import winsound

            winsound.Beep(880, 100)
        except Exception:
            return CueEmissionResult(CueEmissionStatus.FAILED)
        return CueEmissionResult(CueEmissionStatus.EMITTED)
