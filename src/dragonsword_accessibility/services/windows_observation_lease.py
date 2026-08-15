"""Isolated zero-wait Windows observation-lease backend for prerequisite P3-A.

The backend owns the native mutex handle and all physical cleanup.  It has no
production caller and performs no process discovery, game access, scheduling,
polling, retry, or destructor cleanup.
"""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from functools import wraps
import sys
from threading import Lock, RLock, current_thread
from typing import Protocol

from dragonsword_accessibility.services.observation_lease import (
    _AcquisitionOutcome,
    _AcquisitionResult,
    _ReleaseOutcome,
    _ReleaseResult,
)


WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF
ERROR_INVALID_HANDLE = 6
ERROR_ALREADY_EXISTS = 183

_OBSERVATION_LEASE_NAME_V1 = "Local\\5e23d0ab-20cb-4c22-829f-39dd8627ca55"
_DEFAULT_NATIVE = object()
_MAX_GENERATION = (1 << 63) - 1


def _valid_generation(value: object) -> bool:
    return type(value) is int and 1 <= value <= _MAX_GENERATION


class _NativeMutex(Protocol):
    def create(self, name: str) -> object | None: ...

    def wait(self, handle: object, milliseconds: int) -> int: ...

    def release(self, handle: object) -> bool: ...

    def close(self, handle: object) -> bool: ...


class _WindowsMutex:
    """Small private ctypes wrapper around the four approved kernel calls."""

    def __init__(self) -> None:
        if sys.platform != "win32" or not hasattr(ctypes, "WinDLL"):
            raise RuntimeError("observation lease backend unavailable")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        create_mutex = kernel32.CreateMutexW
        create_mutex.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        create_mutex.restype = wintypes.HANDLE

        wait_for_single_object = kernel32.WaitForSingleObject
        wait_for_single_object.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait_for_single_object.restype = wintypes.DWORD

        release_mutex = kernel32.ReleaseMutex
        release_mutex.argtypes = [wintypes.HANDLE]
        release_mutex.restype = wintypes.BOOL

        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        self._create_mutex = create_mutex
        self._wait_for_single_object = wait_for_single_object
        self._release_mutex = release_mutex
        self._close_handle = close_handle
        self._last_error = 0

    def create(self, name: str) -> object | None:
        ctypes.set_last_error(0)
        handle = self._create_mutex(None, False, name)
        self._last_error = ctypes.get_last_error()
        return handle

    def wait(self, handle: object, milliseconds: int) -> int:
        result = self._wait_for_single_object(handle, milliseconds)
        self._last_error = ctypes.get_last_error()
        return int(result)

    def release(self, handle: object) -> bool:
        succeeded = bool(self._release_mutex(handle))
        self._last_error = ctypes.get_last_error()
        return succeeded

    def close(self, handle: object) -> bool:
        succeeded = bool(self._close_handle(handle))
        self._last_error = ctypes.get_last_error()
        return succeeded


_PROCESS_GUARD_SYNC = Lock()
_PROCESS_GUARD_OWNER: object | None = None


def _claim_process_guard(owner: object) -> bool:
    global _PROCESS_GUARD_OWNER
    if not _PROCESS_GUARD_SYNC.acquire(blocking=False):
        return False
    try:
        if _PROCESS_GUARD_OWNER is not None:
            return False
        _PROCESS_GUARD_OWNER = owner
        return True
    finally:
        _PROCESS_GUARD_SYNC.release()


def _release_process_guard(owner: object) -> bool:
    global _PROCESS_GUARD_OWNER
    if not _PROCESS_GUARD_SYNC.acquire(blocking=False):
        return False
    try:
        if _PROCESS_GUARD_OWNER is not owner:
            return False
        _PROCESS_GUARD_OWNER = None
        return True
    finally:
        _PROCESS_GUARD_SYNC.release()


def _reset_process_guard_for_tests(backend: object) -> bool:
    """Reset only when an injected test wrapper proves ownership is absent."""

    global _PROCESS_GUARD_OWNER
    if type(backend) is not WindowsObservationLeaseBackend:
        return False
    native = backend._native
    proof = getattr(native, "_test_prove_no_resource", None)
    if not callable(proof):
        return False
    try:
        if proof() is not True:
            return False
    except Exception:
        return False
    if not _PROCESS_GUARD_SYNC.acquire(blocking=False):
        return False
    try:
        if _PROCESS_GUARD_OWNER is backend._guard_token:
            _PROCESS_GUARD_OWNER = None
            backend._guard_held = False
            return True
        return _PROCESS_GUARD_OWNER is None
    finally:
        _PROCESS_GUARD_SYNC.release()


def _nonblocking_entry(method: Callable[..., bool]) -> Callable[..., bool]:
    """Refuse concurrent entry instead of waiting on instance state."""

    @wraps(method)
    def guarded(
        self: WindowsObservationLeaseBackend,
        *args: object,
        **kwargs: object,
    ) -> bool:
        if not self._lock.acquire(blocking=False):
            return False
        try:
            return method(self, *args, **kwargs)
        finally:
            self._lock.release()

    return guarded


class WindowsObservationLeaseBackend:
    """One-shot synchronous backend structurally compatible with P2."""

    def __init__(
        self,
        *,
        _native: _NativeMutex | object = _DEFAULT_NATIVE,
        _name: str | None = None,
    ) -> None:
        selected_native: _NativeMutex | None
        if _native is _DEFAULT_NATIVE:
            try:
                selected_native = _WindowsMutex()
            except Exception:
                selected_native = None
        else:
            selected_native = _native  # type: ignore[assignment]

        selected_name = _OBSERVATION_LEASE_NAME_V1 if _name is None else _name
        if type(selected_name) is not str or not selected_name:
            selected_native = None
            selected_name = ""

        self._native = selected_native
        self._name = selected_name
        self._lock = RLock()
        self._guard_token = object()
        self._guard_held = False
        self._acquire_attempted = False
        self._release_attempted = False
        self._terminal = False
        self._uncertain = False
        self._handle: object | None = None
        self._owns_mutex = False
        self._generation: int | None = None
        self._acquiring_thread: object | None = None

    def __repr__(self) -> str:
        if self._uncertain:
            state = "unavailable"
        elif self._owns_mutex:
            state = "owned"
        elif self._terminal:
            state = "terminal"
        else:
            state = "ready"
        return f"{type(self).__name__}(state={state!r})"

    @_nonblocking_entry
    def request_acquire(
        self,
        generation: int,
        callback: Callable[[object], bool],
    ) -> bool:
        """Attempt one immediate native acquisition and deliver one result."""

        with self._lock:
            if self._acquire_attempted or self._terminal or self._owns_mutex:
                return False
            self._acquire_attempted = True
            if not _valid_generation(generation) or not callable(callback):
                self._terminal = True
                return False

            self._generation = generation
            self._acquiring_thread = current_thread()
            if not _claim_process_guard(self._guard_token):
                self._terminal = True
                return False
            self._guard_held = True

            if self._native is None:
                self._terminal = True
                self._release_guard_after_certain_cleanup()
                return self._deliver_acquisition(
                    callback,
                    generation,
                    _AcquisitionOutcome.ERROR,
                )

            try:
                handle = self._native.create(self._name)
            except Exception:
                self._terminal = True
                self._uncertain = True
                return self._deliver_acquisition(
                    callback,
                    generation,
                    _AcquisitionOutcome.ERROR,
                )
            if handle is None:
                self._terminal = True
                self._release_guard_after_certain_cleanup()
                return self._deliver_acquisition(
                    callback,
                    generation,
                    _AcquisitionOutcome.ERROR,
                )

            try:
                wait_result = self._native.wait(handle, 0)
            except Exception:
                return self._finish_wait_error(handle, callback, generation)

            if type(wait_result) is not int:
                return self._finish_wait_error(handle, callback, generation)
            if wait_result == WAIT_OBJECT_0:
                return self._finish_acquired(handle, callback, generation)
            if wait_result == WAIT_TIMEOUT:
                return self._finish_closed_nonacquisition(
                    handle,
                    callback,
                    generation,
                    _AcquisitionOutcome.BUSY,
                )
            if wait_result == WAIT_ABANDONED:
                return self._finish_abandoned(handle, callback, generation)
            if wait_result == WAIT_FAILED:
                return self._finish_wait_error(handle, callback, generation)
            return self._finish_wait_error(handle, callback, generation)

    @_nonblocking_entry
    def request_release(
        self,
        generation: int,
        callback: Callable[[object], bool],
    ) -> bool:
        """Perform the single same-thread final release and deliver completion."""

        with self._lock:
            if (
                self._release_attempted
                or not self._owns_mutex
                or self._handle is None
                or not _valid_generation(generation)
                or generation != self._generation
                or not callable(callback)
                or current_thread() is not self._acquiring_thread
            ):
                return False

            self._release_attempted = True
            self._terminal = True
            handle = self._handle
            release_ok = self._call_release(handle)
            close_ok = self._call_close(handle)
            self._handle = None
            self._owns_mutex = False

            cleanup_ok = release_ok and close_ok
            if cleanup_ok:
                cleanup_ok = self._release_guard_after_certain_cleanup()
            if not cleanup_ok:
                self._uncertain = True
            outcome = (
                _ReleaseOutcome.RELEASED if cleanup_ok else _ReleaseOutcome.ERROR
            )
            return self._deliver_release(callback, generation, outcome)

    def _finish_acquired(
        self,
        handle: object,
        callback: Callable[[object], bool],
        generation: int,
    ) -> bool:
        self._handle = handle
        self._owns_mutex = True
        accepted = self._deliver_acquisition(
            callback,
            generation,
            _AcquisitionOutcome.ACQUIRED,
        )
        if accepted is True and self._acquisition_is_consistent(
            handle,
            generation,
        ):
            return True

        if accepted is True:
            self._contain_contradictory_acquisition(handle)
            return False

        self._terminal = True
        release_ok = self._call_release(handle)
        close_ok = self._call_close(handle)
        self._handle = None
        self._owns_mutex = False
        if release_ok and close_ok and self._release_guard_after_certain_cleanup():
            return False
        self._uncertain = True
        return False

    def _acquisition_is_consistent(
        self,
        handle: object,
        generation: int,
    ) -> bool:
        return (
            not self._terminal
            and self._owns_mutex
            and self._handle is handle
            and self._generation == generation
            and self._acquiring_thread is current_thread()
            and self._guard_held
            and not self._release_attempted
        )

    def _contain_contradictory_acquisition(self, handle: object) -> None:
        already_cleaned = self._release_attempted and self._handle is None
        self._terminal = True
        self._uncertain = True
        if not already_cleaned:
            self._call_release(handle)
            self._call_close(handle)
            self._handle = None
            self._owns_mutex = False

    def _finish_abandoned(
        self,
        handle: object,
        callback: Callable[[object], bool],
        generation: int,
    ) -> bool:
        self._handle = handle
        self._owns_mutex = True
        release_ok = self._call_release(handle)
        close_ok = self._call_close(handle)
        self._handle = None
        self._owns_mutex = False
        self._terminal = True
        cleanup_ok = release_ok and close_ok
        if cleanup_ok:
            cleanup_ok = self._release_guard_after_certain_cleanup()
        if not cleanup_ok:
            self._uncertain = True
        outcome = (
            _AcquisitionOutcome.ABANDONED
            if cleanup_ok
            else _AcquisitionOutcome.ERROR
        )
        return self._deliver_acquisition(callback, generation, outcome)

    def _finish_closed_nonacquisition(
        self,
        handle: object,
        callback: Callable[[object], bool],
        generation: int,
        clean_outcome: _AcquisitionOutcome,
    ) -> bool:
        close_ok = self._call_close(handle)
        self._terminal = True
        cleanup_ok = close_ok
        if cleanup_ok:
            cleanup_ok = self._release_guard_after_certain_cleanup()
        if not cleanup_ok:
            self._uncertain = True
        outcome = clean_outcome if cleanup_ok else _AcquisitionOutcome.ERROR
        return self._deliver_acquisition(callback, generation, outcome)

    def _finish_wait_error(
        self,
        handle: object,
        callback: Callable[[object], bool],
        generation: int,
    ) -> bool:
        return self._finish_closed_nonacquisition(
            handle,
            callback,
            generation,
            _AcquisitionOutcome.ERROR,
        )

    def _call_release(self, handle: object) -> bool:
        if self._native is None:
            return False
        try:
            return self._native.release(handle) is True
        except Exception:
            return False

    def _call_close(self, handle: object) -> bool:
        if self._native is None:
            return False
        try:
            return self._native.close(handle) is True
        except Exception:
            return False

    def _release_guard_after_certain_cleanup(self) -> bool:
        if not self._guard_held:
            return False
        released = _release_process_guard(self._guard_token)
        if released:
            self._guard_held = False
        else:
            self._uncertain = True
        return released

    @staticmethod
    def _deliver_acquisition(
        callback: Callable[[object], bool],
        generation: int,
        outcome: _AcquisitionOutcome,
    ) -> bool:
        try:
            return callback(_AcquisitionResult(generation, outcome)) is True
        except Exception:
            return False

    @staticmethod
    def _deliver_release(
        callback: Callable[[object], bool],
        generation: int,
        outcome: _ReleaseOutcome,
    ) -> bool:
        try:
            return callback(_ReleaseResult(generation, outcome)) is True
        except Exception:
            return False
