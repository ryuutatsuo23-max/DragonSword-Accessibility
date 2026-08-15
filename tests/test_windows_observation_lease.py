from __future__ import annotations

import ast
import ctypes
from ctypes import wintypes
from dataclasses import fields
import gc
import multiprocessing
from multiprocessing.connection import wait
import os
from pathlib import Path
import re
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from unittest import mock
import unittest
import uuid

from dragonsword_accessibility.services.observation_lease import (
    ObservationLeaseCoordinator,
    _AcquisitionOutcome,
    _AcquisitionResult,
    _ObservationLeaseBackend,
    _ReleaseOutcome,
    _ReleaseResult,
)
from dragonsword_accessibility.services import windows_observation_lease as lease_module
from dragonsword_accessibility.services.windows_observation_lease import (
    ERROR_ALREADY_EXISTS,
    ERROR_INVALID_HANDLE,
    WAIT_ABANDONED,
    WAIT_FAILED,
    WAIT_OBJECT_0,
    WAIT_TIMEOUT,
    WindowsObservationLeaseBackend,
    _OBSERVATION_LEASE_NAME_V1,
    _WindowsMutex,
    _reset_process_guard_for_tests,
)


ROOT = Path(__file__).resolve().parents[1]
TEST_NAME_A = "Local\\9840e081-1a70-4f73-ae2d-93594004ec2b"
TEST_NAME_B = "Local\\c3fdb323-f270-4217-af67-b419f2c7d284"
_DEFAULT_FAKE_HANDLE = object()


class FakeNative:
    def __init__(
        self,
        *,
        wait_result: int = WAIT_OBJECT_0,
        release_result: bool = True,
        close_result: bool = True,
        handle: object | None = _DEFAULT_FAKE_HANDLE,
        last_error: int = 0,
    ) -> None:
        self.wait_result = wait_result
        self.release_result = release_result
        self.close_result = close_result
        self.handle = object() if handle is _DEFAULT_FAKE_HANDLE else handle
        self.last_error = last_error
        self.calls: list[str] = []
        self.received_name: str | None = None
        self.owned = False
        self.handle_open = False
        self.create_error: Exception | None = None
        self.wait_error: Exception | None = None
        self.release_error: Exception | None = None
        self.close_error: Exception | None = None

    def create(self, name: str) -> object | None:
        self.calls.append("create")
        self.received_name = name
        if self.create_error is not None:
            raise self.create_error
        self.handle_open = self.handle is not None
        return self.handle

    def wait(self, handle: object, milliseconds: int) -> int:
        self.calls.append("wait")
        if handle is not self.handle or milliseconds != 0:
            raise AssertionError("invalid wait request")
        if self.wait_error is not None:
            raise self.wait_error
        if self.wait_result in {WAIT_OBJECT_0, WAIT_ABANDONED}:
            self.owned = True
        return self.wait_result

    def release(self, handle: object) -> bool:
        self.calls.append("release")
        if handle is not self.handle:
            raise AssertionError("invalid release request")
        if self.release_error is not None:
            raise self.release_error
        if self.release_result:
            self.owned = False
        return self.release_result

    def close(self, handle: object) -> bool:
        self.calls.append("close")
        if handle is not self.handle:
            raise AssertionError("invalid close request")
        if self.close_error is not None:
            raise self.close_error
        if self.close_result:
            self.handle_open = False
        return self.close_result

    def _test_prove_no_resource(self) -> bool:
        return not self.owned and not self.handle_open

    def _test_force_cleanup(self) -> None:
        self.owned = False
        self.handle_open = False


class Callback:
    def __init__(self, returned: object = True, *, raises: bool = False) -> None:
        self.returned = returned
        self.raises = raises
        self.results: list[object] = []

    def __call__(self, result: object) -> object:
        self.results.append(result)
        if self.raises:
            raise RuntimeError("private callback exception text")
        return self.returned


def result_outcomes(callback: Callback) -> list[object]:
    return [getattr(item, "outcome", None) for item in callback.results]


class _FakeFunction:
    def __init__(self, returned: int = 1) -> None:
        self.argtypes: object = None
        self.restype: object = None
        self.returned = returned
        self.calls: list[tuple[object, ...]] = []

    def __call__(self, *args: object) -> int:
        self.calls.append(args)
        return self.returned


class WindowsObservationLeaseUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backends: list[WindowsObservationLeaseBackend] = []

    def tearDown(self) -> None:
        for backend in self.backends:
            native = backend._native
            if isinstance(native, FakeNative):
                native._test_force_cleanup()
                if backend._guard_held:
                    self.assertTrue(_reset_process_guard_for_tests(backend))

    def backend(
        self,
        native: FakeNative,
        *,
        name: str = TEST_NAME_A,
    ) -> WindowsObservationLeaseBackend:
        backend = WindowsObservationLeaseBackend(_native=native, _name=name)
        self.backends.append(backend)
        return backend

    def test_exact_constants(self) -> None:
        self.assertEqual(WAIT_OBJECT_0, 0x00000000)
        self.assertEqual(WAIT_ABANDONED, 0x00000080)
        self.assertEqual(WAIT_TIMEOUT, 0x00000102)
        self.assertEqual(WAIT_FAILED, 0xFFFFFFFF)
        self.assertEqual(ERROR_INVALID_HANDLE, 6)
        self.assertEqual(ERROR_ALREADY_EXISTS, 183)

    def test_ctypes_signatures_are_explicit(self) -> None:
        fake_dll = SimpleNamespace(
            CreateMutexW=_FakeFunction(),
            WaitForSingleObject=_FakeFunction(),
            ReleaseMutex=_FakeFunction(),
            CloseHandle=_FakeFunction(),
        )
        load = mock.Mock(return_value=fake_dll)
        with (
            mock.patch.object(lease_module.sys, "platform", "win32"),
            mock.patch.object(
                lease_module.ctypes,
                "WinDLL",
                load,
                create=True,
            ),
        ):
            _WindowsMutex()

        load.assert_called_once_with("kernel32", use_last_error=True)
        self.assertEqual(
            fake_dll.CreateMutexW.argtypes,
            [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR],
        )
        self.assertIs(fake_dll.CreateMutexW.restype, wintypes.HANDLE)
        self.assertEqual(
            fake_dll.WaitForSingleObject.argtypes,
            [wintypes.HANDLE, wintypes.DWORD],
        )
        self.assertIs(fake_dll.WaitForSingleObject.restype, wintypes.DWORD)
        self.assertEqual(fake_dll.ReleaseMutex.argtypes, [wintypes.HANDLE])
        self.assertIs(fake_dll.ReleaseMutex.restype, wintypes.BOOL)
        self.assertEqual(fake_dll.CloseHandle.argtypes, [wintypes.HANDLE])
        self.assertIs(fake_dll.CloseHandle.restype, wintypes.BOOL)

    def test_ctypes_wrapper_preserves_pointer_sized_handle_and_private_error(self) -> None:
        pointer_sized_handle = 1 << (ctypes.sizeof(ctypes.c_void_p) * 8 - 2)
        fake_dll = SimpleNamespace(
            CreateMutexW=_FakeFunction(pointer_sized_handle),
            WaitForSingleObject=_FakeFunction(WAIT_TIMEOUT),
            ReleaseMutex=_FakeFunction(1),
            CloseHandle=_FakeFunction(1),
        )
        with (
            mock.patch.object(lease_module.sys, "platform", "win32"),
            mock.patch.object(
                lease_module.ctypes,
                "WinDLL",
                return_value=fake_dll,
                create=True,
            ),
            mock.patch.object(
                lease_module.ctypes,
                "set_last_error",
                create=True,
            ) as set_last_error,
            mock.patch.object(
                lease_module.ctypes,
                "get_last_error",
                return_value=ERROR_ALREADY_EXISTS,
                create=True,
            ),
        ):
            native = _WindowsMutex()
            self.assertEqual(native.create(TEST_NAME_A), pointer_sized_handle)
            self.assertEqual(native.wait(pointer_sized_handle, 0), WAIT_TIMEOUT)
            self.assertIs(native.close(pointer_sized_handle), True)

        self.assertEqual(fake_dll.CreateMutexW.calls, [(None, False, TEST_NAME_A)])
        self.assertEqual(
            fake_dll.WaitForSingleObject.calls,
            [(pointer_sized_handle, 0)],
        )
        self.assertEqual(fake_dll.CloseHandle.calls, [(pointer_sized_handle,)])
        set_last_error.assert_called_once_with(0)
        self.assertEqual(native._last_error, ERROR_ALREADY_EXISTS)

    def test_production_name_shape_and_privacy(self) -> None:
        shape_ok = re.fullmatch(
            r"Local\\[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            _OBSERVATION_LEASE_NAME_V1,
        )
        self.assertTrue(shape_ok is not None, "production mutex name shape mismatch")
        self.assertTrue(
            "{" not in _OBSERVATION_LEASE_NAME_V1,
            "production mutex name contains an opening brace",
        )
        self.assertTrue(
            "}" not in _OBSERVATION_LEASE_NAME_V1,
            "production mutex name contains a closing brace",
        )
        backend = WindowsObservationLeaseBackend(_native=FakeNative())
        self.backends.append(backend)
        self.assertTrue(
            _OBSERVATION_LEASE_NAME_V1 not in repr(backend),
            "backend representation exposed the production mutex name",
        )
        self.assertFalse(hasattr(lease_module, "__all__"))
        services = __import__(
            "dragonsword_accessibility.services",
            fromlist=["_OBSERVATION_LEASE_NAME_V1"],
        )
        self.assertFalse(hasattr(services, "_OBSERVATION_LEASE_NAME_V1"))

    def test_test_only_name_is_injected(self) -> None:
        native = FakeNative(wait_result=WAIT_TIMEOUT)
        callback = Callback()
        backend = self.backend(native, name=TEST_NAME_B)
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(native.received_name, TEST_NAME_B)
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.BUSY])

    def test_unsupported_platform_reports_categorical_error(self) -> None:
        with mock.patch.object(lease_module.sys, "platform", "unsupported"):
            backend = WindowsObservationLeaseBackend(_name=TEST_NAME_A)
        callback = Callback()
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ERROR])

    def test_null_create_reports_error_and_releases_guard(self) -> None:
        native = FakeNative(handle=None)
        callback = Callback()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(native.calls, ["create"])
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ERROR])
        self.assertFalse(backend._guard_held)
        follow = self.backend(FakeNative(wait_result=WAIT_TIMEOUT), name=TEST_NAME_B)
        self.assertIs(follow.request_acquire(2, Callback()), True)

    def test_pointer_sized_handle_is_not_truncated_or_truthiness_converted(self) -> None:
        handle = 1 << (ctypes.sizeof(ctypes.c_void_p) * 8 - 2)
        native = FakeNative(handle=handle)
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, Callback()), True)
        self.assertEqual(native.calls, ["create", "wait"])
        self.assertIs(backend._handle, handle)
        self.assertIs(backend.request_release(1, Callback()), True)
        self.assertEqual(native.calls, ["create", "wait", "release", "close"])

    def test_create_exception_is_terminal_and_conservative(self) -> None:
        native = FakeNative()
        native.create_error = RuntimeError("private native exception text")
        callback = Callback()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ERROR])
        self.assertTrue(backend._uncertain)
        self.assertTrue(backend._guard_held)

    def test_wait_object_zero_acquires_once(self) -> None:
        native = FakeNative()
        callback = Callback()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(7, callback), True)
        self.assertEqual(native.calls, ["create", "wait"])
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ACQUIRED])
        self.assertTrue(backend._owns_mutex)
        self.assertTrue(backend._guard_held)
        self.assertIs(backend._acquiring_thread, current_thread())

    def test_wait_timeout_closes_before_busy_and_releases_guard(self) -> None:
        native = FakeNative(wait_result=WAIT_TIMEOUT)
        order: list[str] = []

        def callback(result: object) -> bool:
            order.append("callback")
            self.assertIs(result.outcome, _AcquisitionOutcome.BUSY)  # type: ignore[attr-defined]
            return True

        backend = self.backend(native)
        original_close = native.close

        def close(handle: object) -> bool:
            order.append("close")
            return original_close(handle)

        native.close = close  # type: ignore[method-assign]
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(native.calls, ["create", "wait", "close"])
        self.assertEqual(order, ["close", "callback"])
        self.assertFalse(backend._guard_held)

    def test_wait_timeout_close_failure_reports_error_and_retains_guard(self) -> None:
        native = FakeNative(wait_result=WAIT_TIMEOUT, close_result=False)
        callback = Callback()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ERROR])
        self.assertEqual(native.calls, ["create", "wait", "close"])
        self.assertTrue(backend._guard_held)
        self.assertTrue(backend._uncertain)

    def test_abandoned_cleanup_precedes_categorical_refusal(self) -> None:
        native = FakeNative(wait_result=WAIT_ABANDONED)
        callback = Callback()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(native.calls, ["create", "wait", "release", "close"])
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ABANDONED])
        self.assertFalse(backend._guard_held)
        self.assertFalse(backend._owns_mutex)

    def test_abandoned_release_or_close_failure_reports_error(self) -> None:
        for release_ok, close_ok in ((False, True), (True, False), (False, False)):
            with self.subTest(release_ok=release_ok, close_ok=close_ok):
                native = FakeNative(
                    wait_result=WAIT_ABANDONED,
                    release_result=release_ok,
                    close_result=close_ok,
                )
                callback = Callback()
                backend = self.backend(native)
                try:
                    self.assertIs(backend.request_acquire(1, callback), True)
                    self.assertEqual(
                        native.calls,
                        ["create", "wait", "release", "close"],
                    )
                    self.assertEqual(
                        result_outcomes(callback),
                        [_AcquisitionOutcome.ERROR],
                    )
                    self.assertTrue(backend._guard_held)
                    self.assertTrue(backend._uncertain)
                finally:
                    native._test_force_cleanup()
                    if backend._guard_held:
                        self.assertTrue(_reset_process_guard_for_tests(backend))

    def test_wait_failed_unexpected_and_wait_exception_are_errors(self) -> None:
        for wait_result in (WAIT_FAILED, 0x12345678):
            with self.subTest(wait_result=wait_result):
                native = FakeNative(wait_result=wait_result)
                callback = Callback()
                backend = self.backend(native)
                self.assertIs(backend.request_acquire(1, callback), True)
                self.assertEqual(native.calls, ["create", "wait", "close"])
                self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ERROR])
                self.assertFalse(backend._guard_held)

        native = FakeNative()
        native.wait_error = RuntimeError("private wait exception")
        callback = Callback()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(native.calls, ["create", "wait", "close"])
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ERROR])

        failed_close = FakeNative(wait_result=WAIT_FAILED, close_result=False)
        failed_callback = Callback()
        failed_backend = self.backend(failed_close)
        self.assertIs(failed_backend.request_acquire(1, failed_callback), True)
        self.assertEqual(failed_close.calls, ["create", "wait", "close"])
        self.assertEqual(
            result_outcomes(failed_callback),
            [_AcquisitionOutcome.ERROR],
        )
        self.assertTrue(failed_backend._uncertain)
        self.assertTrue(failed_backend._guard_held)

    def test_already_exists_is_informational_only(self) -> None:
        native = FakeNative(last_error=ERROR_ALREADY_EXISTS)
        callback = Callback()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.ACQUIRED])
        self.assertEqual(native.calls, ["create", "wait"])

    def test_callback_requires_literal_true_for_acquired(self) -> None:
        for returned, raises in ((False, False), (1, False), (None, False), (True, True)):
            with self.subTest(returned=returned, raises=raises):
                native = FakeNative()
                callback = Callback(returned, raises=raises)
                backend = self.backend(native)
                self.assertIs(backend.request_acquire(1, callback), False)
                self.assertEqual(native.calls, ["create", "wait", "release", "close"])
                self.assertFalse(backend._guard_held)
                self.assertFalse(backend._owns_mutex)

    def test_nonowned_callback_rejection_returns_false_after_cleanup(self) -> None:
        for wait_result, calls in (
            (WAIT_TIMEOUT, ["create", "wait", "close"]),
            (WAIT_ABANDONED, ["create", "wait", "release", "close"]),
            (WAIT_FAILED, ["create", "wait", "close"]),
        ):
            for returned, raises in ((False, False), (1, False), (True, True)):
                with self.subTest(
                    wait_result=wait_result,
                    returned=returned,
                    raises=raises,
                ):
                    native = FakeNative(wait_result=wait_result)
                    callback = Callback(returned, raises=raises)
                    backend = self.backend(native)
                    self.assertIs(backend.request_acquire(1, callback), False)
                    self.assertEqual(native.calls, calls)
                    self.assertFalse(backend._guard_held)

    def test_rejected_acquired_cleanup_uncertainty_is_permanent(self) -> None:
        native = FakeNative(release_result=False, close_result=True)
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, Callback(False)), False)
        self.assertTrue(backend._uncertain)
        self.assertTrue(backend._guard_held)
        calls = list(native.calls)
        self.assertIs(backend.request_acquire(2, Callback()), False)
        self.assertIs(backend.request_release(1, Callback()), False)
        self.assertEqual(native.calls, calls)

    def test_contradictory_inline_acquisition_is_contained(self) -> None:
        native = FakeNative()
        backend = self.backend(native)
        release_callback = Callback()

        def callback(result: object) -> bool:
            self.assertIs(result.outcome, _AcquisitionOutcome.ACQUIRED)  # type: ignore[attr-defined]
            self.assertIs(backend.request_release(1, release_callback), True)
            return True

        self.assertIs(backend.request_acquire(1, callback), False)
        self.assertEqual(native.calls, ["create", "wait", "release", "close"])
        self.assertEqual(result_outcomes(release_callback), [_ReleaseOutcome.RELEASED])
        self.assertTrue(backend._terminal)
        self.assertTrue(backend._uncertain)
        self.assertFalse(backend._guard_held)
        self.assertFalse(backend._owns_mutex)

    def test_process_local_guard_blocks_recursive_same_process_ownership(self) -> None:
        first_native = FakeNative()
        first = self.backend(first_native)
        self.assertIs(first.request_acquire(1, Callback()), True)

        second_native = FakeNative()
        second_callback = Callback()
        second = self.backend(second_native, name=TEST_NAME_B)
        self.assertIs(second.request_acquire(2, second_callback), False)
        self.assertEqual(second_native.calls, [])
        self.assertEqual(second_callback.results, [])

        self.assertIs(first.request_release(1, Callback()), True)
        third = self.backend(FakeNative(wait_result=WAIT_TIMEOUT), name=TEST_NAME_B)
        self.assertIs(third.request_acquire(3, Callback()), True)

    def test_process_local_guard_blocks_another_thread_and_backend(self) -> None:
        owner = self.backend(FakeNative())
        self.assertIs(owner.request_acquire(1, Callback()), True)
        contender_native = FakeNative()
        contender = self.backend(contender_native, name=TEST_NAME_B)
        contender_callback = Callback()
        results: list[object] = []

        thread = Thread(
            target=lambda: results.append(
                contender.request_acquire(2, contender_callback)
            )
        )
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [False])
        self.assertEqual(contender_native.calls, [])
        self.assertEqual(contender_callback.results, [])
        self.assertTrue(owner._guard_held)
        self.assertIs(owner.request_release(1, Callback()), True)

    def test_acquisition_is_callable_once(self) -> None:
        native = FakeNative(wait_result=WAIT_TIMEOUT)
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, Callback()), True)
        calls = list(native.calls)
        self.assertIs(backend.request_acquire(1, Callback()), False)
        self.assertEqual(native.calls, calls)

    def test_malformed_acquisition_is_terminal_without_native_work(self) -> None:
        for generation, callback in (
            (True, Callback()),
            (0, Callback()),
            ((1 << 63), Callback()),
            (1, object()),
        ):
            with self.subTest(generation=generation, callback=type(callback).__name__):
                native = FakeNative()
                backend = self.backend(native)
                self.assertIs(
                    backend.request_acquire(generation, callback),  # type: ignore[arg-type]
                    False,
                )
                self.assertEqual(native.calls, [])
                self.assertTrue(backend._terminal)
                self.assertIs(backend.request_acquire(1, Callback()), False)

    def test_release_before_acquisition_is_inert(self) -> None:
        native = FakeNative()
        backend = self.backend(native)
        self.assertIs(backend.request_release(1, Callback()), False)
        self.assertEqual(native.calls, [])
        self.assertFalse(backend._release_attempted)

    def test_release_success_and_exact_order(self) -> None:
        native = FakeNative()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(9, Callback()), True)
        callback = Callback()
        self.assertIs(backend.request_release(9, callback), True)
        self.assertEqual(native.calls, ["create", "wait", "release", "close"])
        self.assertEqual(result_outcomes(callback), [_ReleaseOutcome.RELEASED])
        self.assertFalse(backend._guard_held)
        self.assertFalse(backend._owns_mutex)

    def test_every_release_close_failure_combination(self) -> None:
        for release_ok, close_ok in ((True, False), (False, True), (False, False)):
            with self.subTest(release_ok=release_ok, close_ok=close_ok):
                native = FakeNative(
                    release_result=release_ok,
                    close_result=close_ok,
                )
                backend = self.backend(native)
                try:
                    self.assertIs(backend.request_acquire(1, Callback()), True)
                    callback = Callback()
                    self.assertIs(backend.request_release(1, callback), True)
                    self.assertEqual(
                        native.calls,
                        ["create", "wait", "release", "close"],
                    )
                    self.assertEqual(
                        result_outcomes(callback),
                        [_ReleaseOutcome.ERROR],
                    )
                    self.assertTrue(backend._guard_held)
                    self.assertTrue(backend._terminal)
                finally:
                    native._test_force_cleanup()
                    if backend._guard_held:
                        self.assertTrue(_reset_process_guard_for_tests(backend))

    def test_release_exceptions_still_attempt_close_once(self) -> None:
        native = FakeNative()
        native.release_error = RuntimeError("private release failure")
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, Callback()), True)
        callback = Callback()
        self.assertIs(backend.request_release(1, callback), True)
        self.assertEqual(native.calls, ["create", "wait", "release", "close"])
        self.assertEqual(result_outcomes(callback), [_ReleaseOutcome.ERROR])

    def test_release_callback_requires_literal_true_and_never_retries(self) -> None:
        for returned, raises in ((False, False), (1, False), (None, False), (True, True)):
            with self.subTest(returned=returned, raises=raises):
                native = FakeNative()
                backend = self.backend(native)
                self.assertIs(backend.request_acquire(1, Callback()), True)
                callback = Callback(returned, raises=raises)
                self.assertIs(backend.request_release(1, callback), False)
                self.assertEqual(native.calls, ["create", "wait", "release", "close"])
                self.assertFalse(backend._guard_held)
                self.assertIs(backend.request_release(1, Callback()), False)
                self.assertEqual(native.calls, ["create", "wait", "release", "close"])

    def test_error_callback_rejection_is_contained_and_terminal(self) -> None:
        for returned, raises in ((False, False), (1, False), (True, True)):
            with self.subTest(returned=returned, raises=raises):
                native = FakeNative(release_result=False)
                backend = self.backend(native)
                try:
                    self.assertIs(backend.request_acquire(1, Callback()), True)
                    self.assertIs(
                        backend.request_release(
                            1,
                            Callback(returned, raises=raises),
                        ),
                        False,
                    )
                    calls = list(native.calls)
                    self.assertIs(backend.request_release(1, Callback()), False)
                    self.assertEqual(native.calls, calls)
                finally:
                    native._test_force_cleanup()
                    if backend._guard_held:
                        self.assertTrue(_reset_process_guard_for_tests(backend))

    def test_stale_malformed_duplicate_and_wrong_thread_release_make_no_calls(self) -> None:
        native = FakeNative()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(5, Callback()), True)
        calls = list(native.calls)
        for generation in (4, 6, True, 0, "5"):
            with self.subTest(generation=generation):
                self.assertIs(backend.request_release(generation, Callback()), False)  # type: ignore[arg-type]
                self.assertEqual(native.calls, calls)

        results: list[object] = []
        thread = Thread(target=lambda: results.append(backend.request_release(5, Callback())))
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [False])
        self.assertEqual(native.calls, calls)
        self.assertTrue(backend._owns_mutex)
        self.assertTrue(backend._guard_held)

        self.assertIs(backend.request_release(5, Callback()), True)
        calls = list(native.calls)
        self.assertIs(backend.request_release(5, Callback()), False)
        self.assertEqual(native.calls, calls)

    def test_concurrent_instance_entry_refuses_without_wait_or_native_call(self) -> None:
        native = FakeNative()
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, Callback()), True)
        before = list(native.calls)
        locked = Event()
        unlock = Event()

        def hold_instance_lock() -> None:
            with backend._lock:
                locked.set()
                unlock.wait(5)

        holder = Thread(target=hold_instance_lock)
        holder.start()
        self.assertTrue(locked.wait(5))
        try:
            self.assertIs(backend.request_release(1, Callback()), False)
            self.assertEqual(native.calls, before)
        finally:
            unlock.set()
            holder.join(5)
        self.assertFalse(holder.is_alive())
        self.assertIs(backend.request_release(1, Callback()), True)

    def test_guard_reset_requires_proof_of_no_ownership(self) -> None:
        native = FakeNative(release_result=False)
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, Callback(False)), False)
        self.assertFalse(_reset_process_guard_for_tests(backend))
        native.owned = False
        self.assertTrue(_reset_process_guard_for_tests(backend))

        open_native = FakeNative(close_result=False)
        open_backend = self.backend(open_native)
        self.assertIs(open_backend.request_acquire(1, Callback(False)), False)
        self.assertFalse(open_native.owned)
        self.assertTrue(open_native.handle_open)
        self.assertFalse(_reset_process_guard_for_tests(open_backend))
        open_native.handle_open = False
        self.assertTrue(_reset_process_guard_for_tests(open_backend))

    def test_backend_cannot_reset_another_backends_guard(self) -> None:
        owner_native = FakeNative()
        owner = self.backend(owner_native)
        self.assertIs(owner.request_acquire(1, Callback()), True)
        other = self.backend(FakeNative(wait_result=WAIT_TIMEOUT), name=TEST_NAME_B)
        self.assertFalse(_reset_process_guard_for_tests(other))
        self.assertTrue(owner._guard_held)
        self.assertIs(owner.request_release(1, Callback()), True)

    def test_destructor_performs_no_native_call(self) -> None:
        self.assertNotIn("__del__", WindowsObservationLeaseBackend.__dict__)
        native = FakeNative(wait_result=WAIT_TIMEOUT)
        backend = self.backend(native)
        self.assertIs(backend.request_acquire(1, Callback()), True)
        calls = list(native.calls)
        self.backends.remove(backend)
        del backend
        gc.collect()
        self.assertEqual(native.calls, calls)

    def test_representations_do_not_expose_native_details(self) -> None:
        class PrivateHandle:
            def __repr__(self) -> str:
                return "private-handle-text"

        native = FakeNative(handle=PrivateHandle())
        native.wait_error = RuntimeError("private-native-exception")
        backend = self.backend(native, name=TEST_NAME_B)
        callback = Callback()
        self.assertIs(backend.request_acquire(1, callback), True)
        combined = " ".join((repr(backend), str(backend), repr(callback.results)))
        for private in (
            TEST_NAME_B,
            "private-handle-text",
            "private-native-exception",
            str(WAIT_FAILED),
            str(ERROR_INVALID_HANDLE),
        ):
            self.assertNotIn(private, combined)

    def test_structural_p2_protocol_compatibility(self) -> None:
        backend: _ObservationLeaseBackend = self.backend(
            FakeNative(wait_result=WAIT_TIMEOUT)
        )
        callback = Callback()
        self.assertIs(backend.request_acquire(1, callback), True)
        self.assertEqual(result_outcomes(callback), [_AcquisitionOutcome.BUSY])

    def test_callback_payloads_use_exact_private_p2_records(self) -> None:
        native = FakeNative()
        backend = self.backend(native)
        acquired = Callback()
        self.assertIs(backend.request_acquire(17, acquired), True)
        self.assertEqual(len(acquired.results), 1)
        acquisition = acquired.results[0]
        self.assertIs(type(acquisition), _AcquisitionResult)
        self.assertEqual(
            [field.name for field in fields(acquisition)],
            ["generation", "outcome"],
        )
        self.assertEqual(acquisition.generation, 17)  # type: ignore[attr-defined]
        self.assertIs(  # type: ignore[attr-defined]
            acquisition.outcome,
            _AcquisitionOutcome.ACQUIRED,
        )

        released = Callback()
        self.assertIs(backend.request_release(17, released), True)
        self.assertEqual(len(released.results), 1)
        release = released.results[0]
        self.assertIs(type(release), _ReleaseResult)
        self.assertEqual(
            [field.name for field in fields(release)],
            ["generation", "outcome"],
        )
        self.assertEqual(release.generation, 17)  # type: ignore[attr-defined]
        self.assertIs(release.outcome, _ReleaseOutcome.RELEASED)  # type: ignore[attr-defined]

    def test_inline_backend_drives_p2_acquire_and_release_contract(self) -> None:
        native = FakeNative()
        backend = self.backend(native)
        statuses: list[object] = []
        coordinator = ObservationLeaseCoordinator(
            backend=backend,
            sink=statuses.append,
        )
        self.assertIs(coordinator.request_acquire(), True)
        self.assertEqual(coordinator.status.state.name, "ACQUIRED")
        self.assertIs(coordinator.stop(), True)
        self.assertEqual(coordinator.status.state.name, "STOPPED")
        self.assertEqual(coordinator.status.reason.name, "RELEASED")
        self.assertEqual(native.calls, ["create", "wait", "release", "close"])

    def test_process_guard_refusal_maps_cleanly_through_p2(self) -> None:
        owner = self.backend(FakeNative())
        self.assertIs(owner.request_acquire(1, Callback()), True)

        refused_native = FakeNative()
        refused_backend = self.backend(refused_native, name=TEST_NAME_B)
        coordinator = ObservationLeaseCoordinator(
            backend=refused_backend,
            sink=lambda status: None,
        )
        self.assertIs(coordinator.request_acquire(), False)
        self.assertEqual(coordinator.status.state.name, "REFUSED")
        self.assertEqual(coordinator.status.reason.name, "ACQUIRE_REFUSED")
        self.assertEqual(refused_native.calls, [])
        self.assertIs(owner.request_release(1, Callback()), True)


class WindowsObservationLeaseStaticIsolationTests(unittest.TestCase):
    def test_backend_source_has_only_isolated_dependencies_and_native_calls(self) -> None:
        path = (
            ROOT
            / "src"
            / "dragonsword_accessibility"
            / "services"
            / "windows_observation_lease.py"
        )
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        imports = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            (node.module or "")
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        allowed = {
            "__future__",
            "collections.abc",
            "ctypes",
            "functools",
            "sys",
            "threading",
            "typing",
            "dragonsword_accessibility.services.observation_lease",
        }
        self.assertEqual(imports, allowed)
        for prohibited in (
            "PySide6",
            "Tracker",
            "OK Script",
            "OpenProcess",
            "ReadProcessMemory",
            "WriteProcessMemory",
            "CreateThread",
            "sleep(",
        ):
            self.assertTrue(
                prohibited not in text,
                f"prohibited backend reference present: {prohibited}",
            )
        for prohibited_word in (
            "app",
            "engine",
            "target_lock_monitor",
            "memory",
            "input",
            "hotkey",
            "profile",
        ):
            self.assertIsNone(re.search(rf"\b{prohibited_word}\b", text))
        self.assertEqual(text.count("CreateMutexW"), 1)
        self.assertEqual(text.count("WaitForSingleObject"), 1)
        self.assertEqual(text.count("ReleaseMutex"), 1)
        self.assertEqual(text.count("CloseHandle"), 1)

    def test_import_has_no_native_acquisition_call(self) -> None:
        path = (
            ROOT
            / "src"
            / "dragonsword_accessibility"
            / "services"
            / "windows_observation_lease.py"
        )
        tree = ast.parse(path.read_text(encoding="utf-8"))
        top_level_calls = [
            node
            for statement in tree.body
            if not isinstance(
                statement,
                (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
            )
            for node in ast.walk(statement)
            if isinstance(node, ast.Call)
        ]
        native_names = {
            "_WindowsMutex",
            "CreateMutexW",
            "WaitForSingleObject",
            "ReleaseMutex",
            "CloseHandle",
        }
        called_names = {
            node.func.id
            for node in top_level_calls
            if isinstance(node.func, ast.Name)
        } | {
            node.func.attr
            for node in top_level_calls
            if isinstance(node.func, ast.Attribute)
        }
        self.assertTrue(native_names.isdisjoint(called_names))

    def test_private_application_owner_is_sole_production_backend_owner(self) -> None:
        references: list[Path] = []
        source_root = ROOT / "src" / "dragonsword_accessibility"
        for path in source_root.rglob("*.py"):
            if path.name == "windows_observation_lease.py":
                continue
            text = path.read_text(encoding="utf-8")
            if (
                "windows_observation_lease" in text
                or "WindowsObservationLeaseBackend" in text
            ):
                references.append(path)
        self.assertEqual(
            references,
            [ROOT / "src" / "dragonsword_accessibility" / "app.py"],
        )


def _native_owner_helper(
    name: str,
    output: object,
    command: object,
) -> None:
    try:
        backend = WindowsObservationLeaseBackend(_name=name)

        def acquired(result: object) -> bool:
            output.send(("acquire", result.outcome.value))  # type: ignore[attr-defined]
            return True

        accepted = backend.request_acquire(1, acquired)
        if accepted is not True:
            output.send(("request", False))
            return
        instruction = command.recv()
        if instruction == "abandon":
            os._exit(0)

        def released(result: object) -> bool:
            output.send(("release", result.outcome.value))  # type: ignore[attr-defined]
            return True

        if backend.request_release(1, released) is not True:
            output.send(("release-request", False))
    except BaseException:
        try:
            output.send(("helper", "ERROR"))
        except BaseException:
            pass
    finally:
        output.close()
        command.close()


def _native_attempt_helper(
    name: str,
    output: object,
    release_if_acquired: bool,
) -> None:
    try:
        backend = WindowsObservationLeaseBackend(_name=name)
        protected_work = 0
        outcome = "NONE"

        def acquired(result: object) -> bool:
            nonlocal protected_work, outcome
            outcome = result.outcome.value  # type: ignore[attr-defined]
            if result.outcome is _AcquisitionOutcome.ACQUIRED:  # type: ignore[attr-defined]
                protected_work += 1
            return True

        accepted = backend.request_acquire(1, acquired)
        release_outcome = "NONE"
        if (
            accepted is True
            and outcome == _AcquisitionOutcome.ACQUIRED.value
            and release_if_acquired
        ):
            def released(result: object) -> bool:
                nonlocal release_outcome
                release_outcome = result.outcome.value  # type: ignore[attr-defined]
                return True

            backend.request_release(1, released)
        output.send((outcome, protected_work, release_outcome, accepted))
    except BaseException:
        try:
            output.send(("ERROR", 0, "NONE", False))
        except BaseException:
            pass
    finally:
        output.close()


def _new_native_test_name() -> str:
    return f"Local\\{uuid.uuid4()}"


@unittest.skipUnless(os.name == "nt", "native Windows mutex prerequisite unavailable")
class WindowsObservationLeaseNativeIntegrationTests(unittest.TestCase):
    JOIN_SECONDS = 10

    def setUp(self) -> None:
        self.context = multiprocessing.get_context("spawn")
        self.processes: list[multiprocessing.Process] = []
        self.connections: list[object] = []

    def tearDown(self) -> None:
        for process in list(self.processes):
            if process.is_alive():
                process.terminate()
                process.join(self.JOIN_SECONDS)
            self.assertFalse(process.is_alive(), "native helper cleanup failed")
            process.close()
            self.processes.remove(process)
        for connection in list(self.connections):
            connection.close()
            self.connections.remove(connection)
        gc.collect()

    def pipe(self) -> tuple[object, object]:
        receive, send = self.context.Pipe(duplex=False)
        self.connections.extend((receive, send))
        return receive, send

    def close_connection(self, connection: object) -> None:
        connection.close()
        self.connections.remove(connection)

    def start(self, target: object, args: tuple[object, ...]) -> multiprocessing.Process:
        process = self.context.Process(target=target, args=args)
        process.start()
        self.processes.append(process)
        return process

    def receive_bounded(self, connection: object) -> object:
        self.assertEqual(
            wait([connection], timeout=self.JOIN_SECONDS),
            [connection],
            "helper did not report in time",
        )
        return connection.recv()

    def join_clean(self, process: multiprocessing.Process) -> None:
        process.join(self.JOIN_SECONDS)
        timed_out = process.is_alive()
        if process.is_alive():
            process.terminate()
            process.join(self.JOIN_SECONDS)
        if process.is_alive():
            self.fail("bounded native helper termination failed")
        exitcode = process.exitcode
        self.processes.remove(process)
        process.close()
        if timed_out:
            self.fail("bounded native helper did not exit")
        self.assertEqual(exitcode, 0)

    def test_real_zero_wait_contention_and_later_reacquisition(self) -> None:
        name = _new_native_test_name()
        owner_recv, owner_send = self.pipe()
        command_recv, command_send = self.pipe()
        owner = self.start(
            _native_owner_helper,
            (name, owner_send, command_recv),
        )
        self.close_connection(owner_send)
        self.close_connection(command_recv)
        self.assertEqual(
            self.receive_bounded(owner_recv),
            ("acquire", _AcquisitionOutcome.ACQUIRED.value),
        )

        contender_recv, contender_send = self.pipe()
        contender = self.start(
            _native_attempt_helper,
            (name, contender_send, False),
        )
        self.close_connection(contender_send)
        contender_result = self.receive_bounded(contender_recv)
        self.assertEqual(
            contender_result,
            (_AcquisitionOutcome.BUSY.value, 0, "NONE", True),
        )
        self.join_clean(contender)
        self.close_connection(contender_recv)

        command_send.send("release")
        self.close_connection(command_send)
        self.assertEqual(
            self.receive_bounded(owner_recv),
            ("release", _ReleaseOutcome.RELEASED.value),
        )
        self.join_clean(owner)
        self.close_connection(owner_recv)

        later_recv, later_send = self.pipe()
        later = self.start(
            _native_attempt_helper,
            (name, later_send, True),
        )
        self.close_connection(later_send)
        later_result = self.receive_bounded(later_recv)
        self.assertEqual(
            later_result,
            (
                _AcquisitionOutcome.ACQUIRED.value,
                1,
                _ReleaseOutcome.RELEASED.value,
                True,
            ),
        )
        self.join_clean(later)
        self.close_connection(later_recv)

    def test_real_abandonment_is_refused_then_recoverable(self) -> None:
        name = _new_native_test_name()
        keeper = _WindowsMutex()
        keeper_handle = keeper.create(name)
        self.assertIsNotNone(keeper_handle, "test mutex keeper creation failed")
        keeper_close_calls = 0
        try:
            owner_recv, owner_send = self.pipe()
            command_recv, command_send = self.pipe()
            owner = self.start(
                _native_owner_helper,
                (name, owner_send, command_recv),
            )
            self.close_connection(owner_send)
            self.close_connection(command_recv)
            self.assertEqual(
                self.receive_bounded(owner_recv),
                ("acquire", _AcquisitionOutcome.ACQUIRED.value),
            )
            command_send.send("abandon")
            self.close_connection(command_send)
            self.join_clean(owner)
            self.close_connection(owner_recv)

            abandoned_recv, abandoned_send = self.pipe()
            abandoned = self.start(
                _native_attempt_helper,
                (name, abandoned_send, False),
            )
            self.close_connection(abandoned_send)
            abandoned_result = self.receive_bounded(abandoned_recv)
            self.assertEqual(
                abandoned_result,
                (_AcquisitionOutcome.ABANDONED.value, 0, "NONE", True),
            )
            self.join_clean(abandoned)
            self.close_connection(abandoned_recv)
        finally:
            if keeper_handle is not None:
                keeper_close_calls += 1
                self.assertTrue(keeper.close(keeper_handle))
        self.assertEqual(keeper_close_calls, 1)

        later_recv, later_send = self.pipe()
        later = self.start(
            _native_attempt_helper,
            (name, later_send, True),
        )
        self.close_connection(later_send)
        later_result = self.receive_bounded(later_recv)
        self.assertEqual(
            later_result,
            (
                _AcquisitionOutcome.ACQUIRED.value,
                1,
                _ReleaseOutcome.RELEASED.value,
                True,
            ),
        )
        self.join_clean(later)
        self.close_connection(later_recv)


if __name__ == "__main__":
    unittest.main()
