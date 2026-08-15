from __future__ import annotations

import ast
from collections import deque
from dataclasses import FrozenInstanceError, fields, replace
import inspect
from pathlib import Path
from threading import Barrier, Condition, Event, Lock, Thread, current_thread
import unittest

from dragonsword_accessibility.memory.active_slot import ActiveSlotObservationProfile
from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    BuildValidationResult,
    BuildValidationSession,
    ExecutableIdentity,
    ValidationReason,
)
from dragonsword_accessibility.memory.process import OwnedReadOnlyProcess
from dragonsword_accessibility.memory.reader import (
    MemoryReadReason,
    MemoryReadResult,
    MemoryReadState,
)
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationReason,
    ReadPathVerificationResult,
)
from dragonsword_accessibility.memory.target_lock import (
    TargetObservationProfile,
    observe_target_lock,
)
from dragonsword_accessibility.models import (
    BuildValidationState,
    ReadPathVerificationState,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockObservationReason,
    TargetLockObservationResult,
    TargetLockObservationState,
)
from dragonsword_accessibility.services.target_lock_session_worker import (
    TargetLockSessionWorker,
    _CleanupOutcome,
    _CleanupRequest,
    _CleanupResult,
    _ForegroundCheckOutcome,
    _ForegroundCheckResult,
    _IdentityCheckOutcome,
    _IdentityCheckResult,
    _StartupRequest,
    _StartupResult,
    _TransactionRequest,
    _TransactionResult,
    _WorkerLifecycle,
)


ROOT = Path(__file__).resolve().parents[1]
MODULE_BASE = 0x10000000
WORLD = 0x20000000
GAME_INSTANCE = 0x20001000
LOCAL_PLAYERS_DATA = 0x20002000
LOCAL_PLAYER = 0x20003000
CONTROLLER = 0x20004000
PARTY = (0x20005000, 0x20006000, 0x20007000)
TARGET_COMPONENT = 0x20008000
TARGET = 0x20009000


def _pointer(value: int) -> bytes:
    return value.to_bytes(8, "little", signed=False)


class SyntheticTargetReader:
    def __init__(self) -> None:
        active = PARTY[0]
        self.read_calls: list[tuple[int, int]] = []
        self.payloads = {
            (MODULE_BASE + 0x100, 8): _pointer(WORLD),
            (WORLD + 0x120, 8): _pointer(GAME_INSTANCE),
            (GAME_INSTANCE + 0x128, 12): _pointer(LOCAL_PLAYERS_DATA)
            + (1).to_bytes(4, "little", signed=True),
            (LOCAL_PLAYERS_DATA, 8): _pointer(LOCAL_PLAYER),
            (LOCAL_PLAYER + 0x130, 8): _pointer(CONTROLLER),
            (CONTROLLER + 0x148, 1): b"\x00",
            (CONTROLLER + 0x138, 8): _pointer(active),
            (CONTROLLER + 0x140, 8): _pointer(active),
            (CONTROLLER + 0x150, 8): _pointer(PARTY[0]),
            (CONTROLLER + 0x158, 8): _pointer(PARTY[1]),
            (CONTROLLER + 0x160, 8): _pointer(PARTY[2]),
            (active + 0x168, 8): _pointer(TARGET_COMPONENT),
            (TARGET_COMPONENT + 0x170, 8): _pointer(TARGET),
        }

    def read(self, address: int, length: int) -> MemoryReadResult:
        self.read_calls.append((address, length))
        data = self.payloads.get((address, length))
        if data is None:
            return MemoryReadResult(
                MemoryReadState.ERROR,
                MemoryReadReason.BACKEND_FAILURE,
                "Synthetic target mapping is missing.",
            )
        return MemoryReadResult(
            MemoryReadState.SUCCESS,
            MemoryReadReason.EXACT_READ,
            "Synthetic exact read.",
            data,
        )


class SyntheticBackend:
    def __init__(self) -> None:
        self.handle = object()
        self.close_calls = 0
        self.close_threads: list[Thread] = []
        self.close_error: Exception | None = None
        self.on_close: object | None = None

    def open_process(self, process_id: int, desired_access: int) -> object:
        raise AssertionError("worker tests construct only synthetic owned handles")

    def verify_identity(self, process_id: int, handle: object, identity: object) -> None:
        return None

    def read_process_memory(self, handle: object, address: int, length: int) -> bytes:
        raise AssertionError("synthetic operations count reads without a native backend")

    def close_handle(self, handle: object) -> None:
        self.close_calls += 1
        self.close_threads.append(current_thread())
        if self.on_close is not None:
            self.on_close()  # type: ignore[operator]
        if self.close_error is not None:
            raise self.close_error


class ThreadFactory:
    def __init__(self) -> None:
        self.calls = 0
        self.threads: list[Thread] = []
        self.error: Exception | None = None

    def __call__(self, target: object) -> Thread:
        self.calls += 1
        if self.error is not None:
            raise self.error
        thread = Thread(target=target, name="synthetic-target-lock-session-worker")  # type: ignore[arg-type]
        self.threads.append(thread)
        return thread


class ControlDispatcher:
    def __init__(self) -> None:
        self._condition = Condition(Lock())
        self.items: deque[object] = deque()
        self.calls = 0
        self.accept = True
        self.error: Exception | None = None
        self.inline = False

    def __call__(self, delivery: object) -> bool:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.inline:
            delivery()  # type: ignore[operator]
            return True
        if not self.accept:
            return False
        with self._condition:
            self.items.append(delivery)
            self._condition.notify_all()
        return True

    def wait_for_items(self, count: int = 1) -> bool:
        with self._condition:
            return self._condition.wait_for(lambda: len(self.items) >= count, timeout=2)

    def deliver_next(self) -> None:
        with self._condition:
            if not self.items:
                raise AssertionError("no control delivery is queued")
            delivery = self.items.popleft()
        delivery()  # type: ignore[operator]


class SequenceOperation:
    def __init__(self, name: str, values: list[object], log: list[str], threads: list[Thread]) -> None:
        self.name = name
        self.values = values
        self.log = log
        self.threads = threads
        self.calls = 0
        self.entered: Event | None = None
        self.release: Event | None = None

    def __call__(self, *args: object) -> object:
        self.log.append(self.name)
        self.threads.append(current_thread())
        self.calls += 1
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            self.release.wait()
        value = self.values.pop(0) if len(self.values) > 1 else self.values[0]
        if isinstance(value, Exception):
            raise value
        return value


def accepted_observation(present: bool = True) -> TargetLockObservationResult:
    return TargetLockObservationResult(
        TargetLockObservationState.OBSERVED,
        present,
        "Synthetic stable evidence.",
        "Synthetic categorical result.",
        TargetLockObservationReason.TARGET_PRESENT if present else TargetLockObservationReason.TARGET_ABSENT,
    )


class Harness:
    def __init__(self) -> None:
        self.control_thread = current_thread()
        self.profile = BuildProfile(
            1,
            "Synthetic build",
            "FakeGame.exe",
            "FakeGame.exe",
            123,
            "a" * 64,
        )
        self.identity_value = ExecutableIdentity(
            4242,
            "FakeGame.exe",
            "FakeGame.exe",
            Path("synthetic/FakeGame.exe"),
            creation_time=7,
            module_base=MODULE_BASE,
        )
        self.active_profile = ActiveSlotObservationProfile.parse({
            "format_version": 1,
            "build_executable_sha256": self.profile.executable_sha256,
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
        })
        self.target_profile = TargetObservationProfile.parse({
            "format_version": 1,
            "build_executable_sha256": self.profile.executable_sha256,
            "offsets": {
                "field_character_targeting_component_v2": "0x168",
                "targeting_component_lock_on_target": "0x170",
            },
        })
        self.backend = SyntheticBackend()
        self.thread_factory = ThreadFactory()
        self.dispatcher = ControlDispatcher()
        self.log: list[str] = []
        self.factory_threads: list[Thread] = []
        self.operation_threads: list[Thread] = []
        self.session_calls = 0
        self.session: BuildValidationSession | None = None
        self.session_state = BuildValidationState.VALIDATED
        self.session_reason = ValidationReason.EXACT_MATCH
        self.session_error: Exception | None = None
        self.session_foreign = False
        self.session_entered: Event | None = None
        self.session_release: Event | None = None
        self.identity = SequenceOperation(
            "identity",
            [_IdentityCheckResult(_IdentityCheckOutcome.STABLE)],
            self.log,
            self.operation_threads,
        )
        self.foreground = SequenceOperation(
            "foreground",
            [_ForegroundCheckResult(_ForegroundCheckOutcome.MATCHED)],
            self.log,
            self.operation_threads,
        )
        self.rpm_calls = 0
        self.target_readers: list[SyntheticTargetReader] = []

        def read_path(session: BuildValidationSession) -> ReadPathVerificationResult:
            self.log.append("read_path")
            self.operation_threads.append(current_thread())
            self.rpm_calls += 1
            return ReadPathVerificationResult(
                ReadPathVerificationState.VERIFIED,
                ReadPathVerificationReason.PE_SIGNATURE_MATCH,
                "Synthetic PE gate.",
            )

        def observation(
            session: BuildValidationSession,
            verification: ReadPathVerificationResult,
        ) -> TargetLockObservationResult:
            self.log.append("observation")
            self.operation_threads.append(current_thread())
            reader = SyntheticTargetReader()
            self.target_readers.append(reader)
            result = observe_target_lock(
                session,
                verification,
                self.active_profile,
                self.target_profile,
                lambda _: reader,
            )
            self.rpm_calls += len(reader.read_calls)
            return result

        self.read_path = SequenceOperation("read_path", [read_path], [], [])
        self.observation = SequenceOperation("observation", [observation], [], [])
        self.read_path_callable = read_path
        self.observation_callable = observation
        self.completed_at_ns = 111
        self.clock_calls = 0

        def completion_clock() -> int:
            self.log.append("clock")
            self.operation_threads.append(current_thread())
            self.clock_calls += 1
            return self.completed_at_ns

        self.startup_results: list[object] = []
        self.transaction_results: list[object] = []
        self.cleanup_results: list[object] = []
        self.worker = TargetLockSessionWorker(
            profile=self.profile,
            thread_factory=self.thread_factory,
            session_factory=self._session_factory,
            identity_factory=self._factory("identity_factory", self.identity),
            foreground_factory=self._factory("foreground_factory", self.foreground),
            read_path_factory=self._factory("read_path_factory", self.read_path_callable),
            observation_factory=self._factory("observation_factory", self.observation_callable),
            completion_clock=completion_clock,
            control_dispatcher=self.dispatcher,
        )

    def _factory(self, name: str, value: object) -> object:
        def create() -> object:
            self.log.append(name)
            self.factory_threads.append(current_thread())
            return value
        return create

    def _session_factory(self, profile: BuildProfile) -> BuildValidationSession:
        self.log.append("session_factory")
        self.factory_threads.append(current_thread())
        self.session_calls += 1
        if self.session_entered is not None:
            self.session_entered.set()
        if self.session_release is not None:
            self.session_release.wait()
        if self.session_error is not None:
            raise self.session_error
        if self.session_foreign:
            return object()  # type: ignore[return-value]
        accepted = self.session_state is BuildValidationState.VALIDATED
        result = BuildValidationResult(
            self.session_state,
            self.session_reason,
            "Synthetic validation.",
            self.profile.label,
            self.identity_value if accepted else None,
            self.profile.executable_sha256 if accepted else None,
        )
        process = OwnedReadOnlyProcess(self.backend, 4242, self.backend.handle)
        self.session = BuildValidationSession(result, process)
        return self.session

    def start(self) -> _StartupRequest:
        request = _StartupRequest(3, 7)
        if not self.worker.start(request, self.startup_results.append):
            raise AssertionError("worker startup was refused")
        return request

    def accept_start(self) -> _StartupResult:
        request = self.start()
        if not self.dispatcher.wait_for_items():
            raise AssertionError("startup result was not queued")
        self.dispatcher.deliver_next()
        result = self.startup_results[-1]
        if type(result) is not _StartupResult:
            raise AssertionError("unexpected startup result")
        self.assert_startup_matches(request, result)
        return result

    @staticmethod
    def assert_startup_matches(request: _StartupRequest, result: _StartupResult) -> None:
        if (result.monitor_generation, result.session_generation) != (
            request.monitor_generation,
            request.session_generation,
        ):
            raise AssertionError("startup generations did not match")

    def submit(self, generation: int = 1, started_at_ns: int = 100) -> _TransactionRequest:
        request = _TransactionRequest(3, 7, generation, started_at_ns)
        if not self.worker.submit(request, self.transaction_results.append):
            raise AssertionError("transaction was refused")
        return request

    def wait_transaction(self) -> _TransactionResult:
        if not self.dispatcher.wait_for_items():
            raise AssertionError("transaction result was not queued")
        self.dispatcher.deliver_next()
        result = self.transaction_results[-1]
        if type(result) is not _TransactionResult:
            raise AssertionError("unexpected transaction result")
        return result

    def stop(self, monitor_generation: int = 4, session_generation: int = 8) -> _CleanupRequest:
        request = _CleanupRequest(monitor_generation, session_generation)
        if not self.worker.stop(request, self.cleanup_results.append):
            raise AssertionError("worker stop was refused")
        return request

    def finish_stop(self) -> _CleanupResult:
        if not self.dispatcher.wait_for_items():
            raise AssertionError("cleanup result was not queued")
        self.join_thread()
        self.dispatcher.deliver_next()
        result = self.cleanup_results[-1]
        if type(result) is not _CleanupResult:
            raise AssertionError("unexpected cleanup result")
        return result

    def join_thread(self) -> None:
        if not self.thread_factory.threads:
            raise AssertionError("worker thread was not constructed")
        thread = self.thread_factory.threads[0]
        thread.join(timeout=2)
        if thread.is_alive():
            raise AssertionError("synthetic worker thread did not terminate")


class RecordAndConstructionTests(unittest.TestCase):
    def test_records_are_frozen_strict_and_sanitized(self) -> None:
        request = _StartupRequest(1, 2)
        with self.assertRaises(FrozenInstanceError):
            request.monitor_generation = 4  # type: ignore[misc]
        for constructor in (
            lambda: _StartupRequest(True, 1),
            lambda: _TransactionRequest(1, 2, -1, 3),
            lambda: _CleanupRequest(1, (1 << 63)),
            lambda: _IdentityCheckResult("stable"),
            lambda: _ForegroundCheckResult("matched"),
        ):
            with self.assertRaises((TypeError, ValueError)):
                constructor()
        self.assertEqual({item.name for item in fields(_StartupRequest)}, {"monitor_generation", "session_generation"})
        self.assertEqual({item.name for item in fields(_CleanupResult)}, {"monitor_generation", "session_generation", "outcome"})
        text = " ".join(
            repr(value)
            for value in (
                _StartupResult(1, 2, TargetLockMonitorReason.WAITING),
                _TransactionResult(1, 2, 3, 4, TargetLockMonitorReason.TARGET_PRESENT, TargetLockFactState.PRESENT),
                _CleanupResult(5, 6, _CleanupOutcome.COMPLETED),
            )
        ).lower()
        for forbidden in ("pid", "path", "digest", "handle", "address", "pointer", "bytes", "native", "exception"):
            self.assertNotIn(forbidden, text)

    def test_worker_requires_injected_profile_and_has_no_defaults(self) -> None:
        signature = inspect.signature(TargetLockSessionWorker)
        self.assertTrue(
            all(
                parameter.default is inspect.Parameter.empty
                for name, parameter in signature.parameters.items()
                if name != "self"
            )
        )
        harness = Harness()
        with self.assertRaises(TypeError):
            TargetLockSessionWorker(  # type: ignore[arg-type]
                profile=object(),
                thread_factory=harness.thread_factory,
                session_factory=harness._session_factory,
                identity_factory=harness._factory("i", harness.identity),
                foreground_factory=harness._factory("f", harness.foreground),
                read_path_factory=harness._factory("r", harness.read_path_callable),
                observation_factory=harness._factory("o", harness.observation_callable),
                completion_clock=lambda: 1,
                control_dispatcher=harness.dispatcher,
            )


class StartupLifecycleTests(unittest.TestCase):
    def test_startup_is_asynchronous_worker_owned_and_zero_pe_reads(self) -> None:
        harness = Harness()
        request = harness.start()
        self.assertEqual(harness.startup_results, [])
        self.assertEqual(harness.thread_factory.calls, 1)
        self.assertTrue(harness.dispatcher.wait_for_items())
        harness.dispatcher.deliver_next()
        result = harness.startup_results[-1]
        self.assertEqual(result, _StartupResult(request.monitor_generation, request.session_generation, TargetLockMonitorReason.WAITING))
        self.assertEqual(harness.session_calls, 1)
        self.assertEqual(harness.rpm_calls, 0)
        self.assertIs(harness.worker._state, _WorkerLifecycle.READY)
        worker_thread = harness.worker._worker_thread
        self.assertIs(worker_thread, harness.thread_factory.threads[0])
        self.assertIsNot(worker_thread, harness.control_thread)
        self.assertTrue(all(value is worker_thread for value in harness.factory_threads))
        harness.stop()
        harness.finish_stop()

    def test_startup_refusal_error_malformed_and_partial_cleanup(self) -> None:
        cases = (
            (BuildValidationState.REFUSED, ValidationReason.WRONG_HASH, TargetLockMonitorReason.VALIDATION_REFUSED),
            (BuildValidationState.REFUSED, ValidationReason.UNSUPPORTED_OS, TargetLockMonitorReason.UNSUPPORTED_PLATFORM),
            (BuildValidationState.REFUSED, ValidationReason.PROCESS_MISSING, TargetLockMonitorReason.PROCESS_EXIT),
            (BuildValidationState.ERROR, ValidationReason.UNEXPECTED_FAILURE, TargetLockMonitorReason.VALIDATION_ERROR),
        )
        for state, validation_reason, expected in cases:
            with self.subTest(expected=expected):
                harness = Harness()
                harness.session_state = state
                harness.session_reason = validation_reason
                harness.start()
                self.assertTrue(harness.dispatcher.wait_for_items())
                harness.dispatcher.deliver_next()
                self.assertIs(harness.startup_results[-1].reason, expected)
                self.assertEqual(harness.backend.close_calls, 1)
                harness.stop()
                cleanup = harness.finish_stop()
                self.assertIs(cleanup.outcome, _CleanupOutcome.COMPLETED)
                self.assertEqual(harness.backend.close_calls, 1)

        malformed = Harness()
        malformed.session_foreign = True
        malformed.start()
        self.assertTrue(malformed.dispatcher.wait_for_items())
        malformed.dispatcher.deliver_next()
        self.assertIs(malformed.startup_results[-1].reason, TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT)
        malformed.stop()
        malformed.finish_stop()

        incoherent = Harness()
        incoherent.session_state = BuildValidationState.NOT_CONNECTED
        incoherent.session_reason = ValidationReason.NOT_CONFIGURED
        incoherent.start()
        self.assertTrue(incoherent.dispatcher.wait_for_items())
        incoherent.dispatcher.deliver_next()
        self.assertIs(
            incoherent.startup_results[-1].reason,
            TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT,
        )
        incoherent.stop()
        incoherent.finish_stop()
        self.assertEqual(incoherent.backend.close_calls, 1)

        error = Harness()
        error.session_error = RuntimeError("private startup detail")
        error.start()
        self.assertTrue(error.dispatcher.wait_for_items())
        error.dispatcher.deliver_next()
        self.assertIs(error.startup_results[-1].reason, TargetLockMonitorReason.VALIDATION_ERROR)
        error.stop()
        error.finish_stop()

    def test_dependency_factory_exceptions_and_noncallables_are_categorical(self) -> None:
        for field_name in (
            "_identity_factory",
            "_foreground_factory",
            "_read_path_factory",
            "_observation_factory",
        ):
            for mode in ("exception", "noncallable"):
                with self.subTest(field=field_name, mode=mode):
                    harness = Harness()
                    if mode == "exception":
                        setattr(
                            harness.worker,
                            field_name,
                            lambda: (_ for _ in ()).throw(RuntimeError("private factory")),
                        )
                        expected = TargetLockMonitorReason.WORKER_CREATION_FAILED
                    else:
                        setattr(harness.worker, field_name, lambda: object())
                        expected = TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
                    harness.start()
                    self.assertTrue(harness.dispatcher.wait_for_items())
                    harness.dispatcher.deliver_next()
                    self.assertIs(harness.startup_results[-1].reason, expected)
                    self.assertEqual(harness.session_calls, 0)
                    harness.stop()
                    harness.finish_stop()

    def test_malformed_loaded_session_result_closes_on_worker_and_reports_categorical_failure(self) -> None:
        harness = Harness()

        def malformed_session(profile: BuildProfile) -> BuildValidationSession:
            harness.session_calls += 1
            harness.factory_threads.append(current_thread())
            process = OwnedReadOnlyProcess(harness.backend, 4242, harness.backend.handle)
            session = BuildValidationSession(object(), process)  # type: ignore[arg-type]
            harness.session = session
            return session

        harness.worker._session_factory = malformed_session
        harness.start()
        self.assertTrue(harness.dispatcher.wait_for_items())
        harness.dispatcher.deliver_next()
        self.assertIs(
            harness.startup_results[-1].reason,
            TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT,
        )
        harness.stop()
        cleanup = harness.finish_stop()
        self.assertIs(cleanup.outcome, _CleanupOutcome.COMPLETED)
        self.assertEqual(harness.backend.close_calls, 1)
        self.assertEqual(harness.backend.close_threads, [harness.worker._worker_thread])

    def test_stop_during_startup_closes_on_worker_and_suppresses_late_startup(self) -> None:
        harness = Harness()
        harness.session_entered = Event()
        harness.session_release = Event()
        harness.start()
        self.assertTrue(harness.session_entered.wait(timeout=2))
        harness.stop()
        harness.session_release.set()
        cleanup = harness.finish_stop()
        self.assertEqual(harness.startup_results, [])
        self.assertIs(cleanup.outcome, _CleanupOutcome.COMPLETED)
        self.assertEqual(harness.backend.close_calls, 1)
        self.assertEqual(harness.backend.close_threads, [harness.worker._worker_thread])

    def test_stop_during_startup_preserves_partial_close_failure(self) -> None:
        harness = Harness()
        harness.backend.close_error = RuntimeError("private close failure")
        harness.session_entered = Event()
        harness.session_release = Event()
        harness.start()
        self.assertTrue(harness.session_entered.wait(timeout=2))
        harness.stop()
        harness.session_release.set()
        cleanup = harness.finish_stop()
        self.assertEqual(harness.startup_results, [])
        self.assertIs(cleanup.outcome, _CleanupOutcome.ERROR)
        self.assertEqual(harness.backend.close_calls, 1)
        self.assertEqual(harness.backend.close_threads, [harness.worker._worker_thread])

    def test_partial_startup_close_executes_outside_worker_condition(self) -> None:
        harness = Harness()
        harness.session_entered = Event()
        harness.session_release = Event()
        reentered = Event()
        stop_results: list[bool] = []

        def reenter_stop() -> None:
            stop_results.append(harness.worker.stop(
                _CleanupRequest(5, 9), harness.cleanup_results.append
            ))
            reentered.set()

        harness.backend.on_close = reenter_stop
        harness.start()
        self.assertTrue(harness.session_entered.wait(timeout=2))
        harness.stop()
        harness.session_release.set()
        self.assertTrue(reentered.wait(timeout=2))
        cleanup = harness.finish_stop()
        self.assertEqual(stop_results, [False])
        self.assertIs(cleanup.outcome, _CleanupOutcome.COMPLETED)

    def test_stop_before_worker_entry_starts_no_session_or_dependency_activity(self) -> None:
        harness = Harness()
        gate = Event()

        def gated_thread_factory(target: object) -> Thread:
            thread = Thread(
                target=lambda: (gate.wait(), target()),  # type: ignore[operator]
                name="synthetic-gated-target-lock-worker",
            )
            harness.thread_factory.calls += 1
            harness.thread_factory.threads.append(thread)
            return thread

        harness.worker._thread_factory = gated_thread_factory
        harness.start()
        harness.stop()
        gate.set()
        cleanup = harness.finish_stop()
        self.assertIs(cleanup.outcome, _CleanupOutcome.COMPLETED)
        self.assertEqual(harness.session_calls, 0)
        self.assertEqual(harness.factory_threads, [])
        self.assertEqual(harness.rpm_calls, 0)

    def test_thread_factory_reentrant_stop_cannot_deadlock_or_start_dependencies(self) -> None:
        harness = Harness()
        stop_results: list[bool] = []

        def reentrant_factory(target: object) -> Thread:
            stop_results.append(harness.worker.stop(
                _CleanupRequest(4, 8), harness.cleanup_results.append
            ))
            thread = Thread(target=target, name="synthetic-reentrant-factory")  # type: ignore[arg-type]
            harness.thread_factory.calls += 1
            harness.thread_factory.threads.append(thread)
            return thread

        harness.worker._thread_factory = reentrant_factory
        self.assertTrue(
            harness.worker.start(_StartupRequest(3, 7), harness.startup_results.append)
        )
        self.assertTrue(harness.dispatcher.wait_for_items())
        harness.join_thread()
        harness.dispatcher.deliver_next()
        self.assertEqual(stop_results, [True])
        self.assertEqual(harness.startup_results, [])
        self.assertEqual(harness.session_calls, 0)
        self.assertEqual(harness.factory_threads, [])
        self.assertEqual(harness.rpm_calls, 0)
        self.assertIs(harness.cleanup_results[-1].outcome, _CleanupOutcome.COMPLETED)

    def test_one_start_one_thread_no_restart_or_replacement(self) -> None:
        harness = Harness()
        harness.accept_start()
        self.assertFalse(harness.worker.start(_StartupRequest(3, 7), harness.startup_results.append))
        self.assertEqual(harness.thread_factory.calls, 1)
        harness.stop()
        harness.finish_stop()
        self.assertFalse(harness.worker.start(_StartupRequest(4, 8), harness.startup_results.append))
        self.assertEqual(harness.thread_factory.calls, 1)

    def test_malformed_or_daemon_thread_is_refused_before_startup_activity(self) -> None:
        class StartFailureThread(Thread):
            def start(self) -> None:
                raise RuntimeError("private start failure")

        for supplied in (
            object(),
            Thread(target=lambda: None, name="synthetic-daemon", daemon=True),
            StartFailureThread(target=lambda: None, name="synthetic-start-failure"),
        ):
            with self.subTest(supplied=type(supplied).__name__):
                harness = Harness()
                harness.worker._thread_factory = lambda target, supplied=supplied: supplied  # type: ignore[assignment,return-value]
                self.assertFalse(
                    harness.worker.start(_StartupRequest(3, 7), harness.startup_results.append)
                )
                self.assertEqual(harness.session_calls, 0)
                self.assertEqual(harness.factory_threads, [])
                self.assertEqual(harness.rpm_calls, 0)

        factory_error = Harness()
        factory_error.thread_factory.error = RuntimeError("private thread factory")
        self.assertFalse(
            factory_error.worker.start(
                _StartupRequest(3, 7), factory_error.startup_results.append
            )
        )
        self.assertEqual(factory_error.session_calls, 0)

    def test_inline_wrong_context_and_dispatch_failure_fail_closed(self) -> None:
        for mode in ("inline", "refused", "error"):
            with self.subTest(mode=mode):
                harness = Harness()
                if mode == "inline":
                    harness.dispatcher.inline = True
                elif mode == "refused":
                    harness.dispatcher.accept = False
                else:
                    harness.dispatcher.error = RuntimeError("private dispatcher")
                harness.start()
                harness.join_thread()
                self.assertEqual(harness.startup_results, [])
                self.assertIs(harness.worker._state, _WorkerLifecycle.STOPPED)
                self.assertEqual(harness.backend.close_calls, 1)

    def test_async_callback_exception_is_contained_and_forces_private_cleanup(self) -> None:
        harness = Harness()

        def failing_callback(result: object) -> None:
            raise RuntimeError("private callback failure")

        self.assertTrue(harness.worker.start(_StartupRequest(3, 7), failing_callback))
        self.assertTrue(harness.dispatcher.wait_for_items())
        harness.dispatcher.deliver_next()
        harness.join_thread()
        self.assertIs(harness.worker._state, _WorkerLifecycle.STOPPED)
        self.assertEqual(harness.backend.close_calls, 1)
        self.assertEqual(harness.backend.close_threads, [harness.worker._worker_thread])


class TransactionTests(unittest.TestCase):
    def test_success_exact_order_exact_27_calls_and_worker_thread_only_use(self) -> None:
        harness = Harness()
        harness.accept_start()
        harness.log.clear()
        harness.factory_threads.clear()
        request = harness.submit()
        result = harness.wait_transaction()
        self.assertEqual(
            harness.log,
            ["identity", "foreground", "read_path", "observation", "foreground", "identity", "foreground", "clock"],
        )
        self.assertEqual(len(harness.target_readers), 1)
        self.assertEqual(len(harness.target_readers[0].read_calls), 26)
        self.assertEqual(harness.rpm_calls, 27)
        self.assertEqual(result, _TransactionResult(3, 7, 1, 111, TargetLockMonitorReason.TARGET_PRESENT, TargetLockFactState.PRESENT))
        self.assertEqual(request.started_at_ns, 100)
        worker_thread = harness.worker._worker_thread
        self.assertTrue(all(value is worker_thread for value in harness.operation_threads))
        self.assertEqual(harness.session_calls, 1)
        harness.stop()
        cleanup = harness.finish_stop()
        self.assertIs(cleanup.outcome, _CleanupOutcome.COMPLETED)
        self.assertEqual(harness.backend.close_calls, 1)
        self.assertEqual(harness.backend.close_threads, [worker_thread])

    def test_waiting_has_zero_reads_and_only_one_queued_or_running_transaction(self) -> None:
        harness = Harness()
        harness.accept_start()
        self.assertEqual(harness.rpm_calls, 0)
        entered = Event()
        release = Event()
        original = harness.observation_callable

        def blocking_observation(session: BuildValidationSession, verification: ReadPathVerificationResult) -> TargetLockObservationResult:
            entered.set()
            release.wait()
            return original(session, verification)

        harness.worker._observation = blocking_observation
        harness.submit()
        self.assertTrue(entered.wait(timeout=2))
        self.assertFalse(harness.worker.submit(_TransactionRequest(3, 7, 2, 101), harness.transaction_results.append))
        release.set()
        harness.wait_transaction()
        harness.stop()
        harness.finish_stop()

    def test_barrier_controlled_simultaneous_submissions_accept_exactly_one(self) -> None:
        harness = Harness()
        harness.accept_start()
        entered = Event()
        release = Event()
        harness.identity.entered = entered
        harness.identity.release = release
        barrier = Barrier(3)
        outcomes: list[bool] = []

        def submit(generation: int) -> None:
            barrier.wait()
            outcomes.append(harness.worker.submit(
                _TransactionRequest(3, 7, generation, 100),
                harness.transaction_results.append,
            ))

        threads = [Thread(target=submit, args=(generation,)) for generation in (1, 2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sorted(outcomes), [False, True])
        self.assertTrue(entered.wait(timeout=2))
        release.set()
        result = harness.wait_transaction()
        self.assertIn(result.transaction_generation, (1, 2))
        self.assertEqual(len(harness.transaction_results), 1)
        harness.stop()
        harness.finish_stop()

    def test_duplicate_stale_wrong_generation_and_malformed_submissions_are_refused(self) -> None:
        harness = Harness()
        harness.accept_start()
        self.assertFalse(harness.worker.submit(_TransactionRequest(4, 7, 1, 1), harness.transaction_results.append))
        self.assertFalse(harness.worker.submit(_TransactionRequest(3, 8, 1, 1), harness.transaction_results.append))
        self.assertFalse(harness.worker.submit(object(), harness.transaction_results.append))  # type: ignore[arg-type]
        harness.submit(2)
        harness.wait_transaction()
        self.assertFalse(harness.worker.submit(_TransactionRequest(3, 7, 2, 102), harness.transaction_results.append))
        harness.stop()
        harness.finish_stop()

    def test_identity_mappings_stop_at_first_gate(self) -> None:
        cases = (
            (_IdentityCheckOutcome.CHANGED, TargetLockMonitorReason.IDENTITY_CHANGED),
            (_IdentityCheckOutcome.PROCESS_EXIT, TargetLockMonitorReason.PROCESS_EXIT),
            (_IdentityCheckOutcome.REFUSED, TargetLockMonitorReason.IDENTITY_REFUSED),
            (_IdentityCheckOutcome.UNSUPPORTED, TargetLockMonitorReason.UNSUPPORTED_PLATFORM),
            (_IdentityCheckOutcome.ERROR, TargetLockMonitorReason.IDENTITY_ERROR),
        )
        for outcome, expected in cases:
            with self.subTest(outcome=outcome):
                harness = Harness()
                harness.identity.values = [_IdentityCheckResult(outcome)]
                harness.accept_start()
                harness.submit()
                result = harness.wait_transaction()
                self.assertIs(result.reason, expected)
                self.assertEqual(harness.rpm_calls, 0)
                harness.stop()
                harness.finish_stop()

    def test_foreground_mappings_and_post_read_checks(self) -> None:
        cases = (
            (_ForegroundCheckOutcome.MISMATCH, TargetLockMonitorReason.FOREGROUND_MISMATCH),
            (_ForegroundCheckOutcome.UNAVAILABLE, TargetLockMonitorReason.FOREGROUND_UNAVAILABLE),
            (_ForegroundCheckOutcome.UNSUPPORTED, TargetLockMonitorReason.UNSUPPORTED_PLATFORM),
            (_ForegroundCheckOutcome.ERROR, TargetLockMonitorReason.FOREGROUND_ERROR),
        )
        for outcome, expected in cases:
            with self.subTest(outcome=outcome):
                harness = Harness()
                harness.foreground.values = [_ForegroundCheckResult(outcome)]
                harness.accept_start()
                harness.submit()
                result = harness.wait_transaction()
                self.assertIs(result.reason, expected)
                self.assertEqual(harness.rpm_calls, 0)
                harness.stop()
                harness.finish_stop()

        post = Harness()
        post.foreground.values = [
            _ForegroundCheckResult(_ForegroundCheckOutcome.MATCHED),
            _ForegroundCheckResult(_ForegroundCheckOutcome.MISMATCH),
        ]
        post.accept_start()
        post.submit()
        result = post.wait_transaction()
        self.assertIs(result.reason, TargetLockMonitorReason.FOREGROUND_MISMATCH)
        self.assertEqual(post.rpm_calls, 27)
        post.stop()
        post.finish_stop()

    def test_post_read_identity_and_final_foreground_stop_at_exact_boundaries(self) -> None:
        identity = Harness()
        identity.identity.values = [
            _IdentityCheckResult(_IdentityCheckOutcome.STABLE),
            _IdentityCheckResult(_IdentityCheckOutcome.CHANGED),
        ]
        identity.accept_start()
        identity.log.clear()
        identity.submit()
        result = identity.wait_transaction()
        self.assertIs(result.reason, TargetLockMonitorReason.IDENTITY_CHANGED)
        self.assertEqual(
            identity.log,
            ["identity", "foreground", "read_path", "observation", "foreground", "identity", "clock"],
        )
        identity.stop()
        identity.finish_stop()

        publication = Harness()
        publication.foreground.values = [
            _ForegroundCheckResult(_ForegroundCheckOutcome.MATCHED),
            _ForegroundCheckResult(_ForegroundCheckOutcome.MATCHED),
            _ForegroundCheckResult(_ForegroundCheckOutcome.MISMATCH),
        ]
        publication.accept_start()
        publication.log.clear()
        publication.submit()
        result = publication.wait_transaction()
        self.assertIs(result.reason, TargetLockMonitorReason.FOREGROUND_MISMATCH)
        self.assertEqual(
            publication.log,
            ["identity", "foreground", "read_path", "observation", "foreground", "identity", "foreground", "clock"],
        )
        publication.stop()
        publication.finish_stop()

    def test_read_path_and_observation_mappings(self) -> None:
        read_cases = (
            (ReadPathVerificationState.NOT_REQUESTED, ReadPathVerificationReason.NOT_REQUESTED, TargetLockMonitorReason.READ_PATH_REFUSED),
            (ReadPathVerificationState.REFUSED, ReadPathVerificationReason.SIGNATURE_MISMATCH, TargetLockMonitorReason.READ_PATH_REFUSED),
            (ReadPathVerificationState.ERROR, ReadPathVerificationReason.READ_FAILURE, TargetLockMonitorReason.READ_PATH_ERROR),
        )
        for state, reason, expected in read_cases:
            with self.subTest(state=state):
                harness = Harness()

                def read_path(session: BuildValidationSession, state: ReadPathVerificationState = state, reason: ReadPathVerificationReason = reason) -> ReadPathVerificationResult:
                    harness.rpm_calls += 1
                    return ReadPathVerificationResult(state, reason, "Synthetic read outcome.")

                harness.worker._read_path = read_path
                harness.accept_start()
                harness.worker._read_path = read_path
                harness.submit()
                result = harness.wait_transaction()
                self.assertIs(result.reason, expected)
                self.assertEqual(harness.rpm_calls, 1)
                harness.stop()
                harness.finish_stop()

        observation_cases = (
            (TargetLockObservationState.UNAVAILABLE, TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED, TargetLockMonitorReason.EVIDENCE_CHANGED),
            (TargetLockObservationState.UNAVAILABLE, TargetLockObservationReason.PARTIAL_READ, TargetLockMonitorReason.OBSERVATION_UNAVAILABLE),
            (TargetLockObservationState.REFUSED, TargetLockObservationReason.READER_REFUSED, TargetLockMonitorReason.OBSERVATION_REFUSED),
            (TargetLockObservationState.ERROR, TargetLockObservationReason.BACKEND_ERROR, TargetLockMonitorReason.OBSERVATION_ERROR),
        )
        for state, reason_code, expected in observation_cases:
            with self.subTest(state=state, reason=reason_code):
                harness = Harness()

                def observation(session: BuildValidationSession, verification: ReadPathVerificationResult, state: TargetLockObservationState = state, reason_code: TargetLockObservationReason = reason_code) -> TargetLockObservationResult:
                    harness.rpm_calls += 26
                    return TargetLockObservationResult(state, None, "Synthetic evidence.", "Synthetic reason.", reason_code)

                harness.accept_start()
                harness.worker._observation = observation
                harness.submit()
                result = harness.wait_transaction()
                self.assertIs(result.reason, expected)
                self.assertEqual(harness.rpm_calls, 27)
                harness.stop()
                harness.finish_stop()

        target_changed = Harness()
        target_changed.accept_start()
        target_changed.worker._observation = lambda session, verification: TargetLockObservationResult(
            TargetLockObservationState.UNAVAILABLE,
            None,
            "Synthetic target evidence changed.",
            "Synthetic target evidence changed.",
            TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
        )
        target_changed.submit()
        self.assertIs(
            target_changed.wait_transaction().reason,
            TargetLockMonitorReason.EVIDENCE_CHANGED,
        )
        target_changed.stop()
        target_changed.finish_stop()

        absent = Harness()
        absent.accept_start()
        absent.worker._observation = lambda session, verification: accepted_observation(False)
        absent.submit()
        absent_result = absent.wait_transaction()
        self.assertIs(absent_result.reason, TargetLockMonitorReason.TARGET_ABSENT)
        self.assertIs(absent_result.fact_state, TargetLockFactState.ABSENT)
        absent.stop()
        absent.finish_stop()

    def test_dependency_exceptions_and_malformed_results_are_sanitized(self) -> None:
        cases = (
            ("identity", TargetLockMonitorReason.IDENTITY_ERROR),
            ("foreground", TargetLockMonitorReason.FOREGROUND_ERROR),
            ("read_path", TargetLockMonitorReason.READ_PATH_ERROR),
            ("observation", TargetLockMonitorReason.OBSERVATION_ERROR),
        )
        for scope, expected in cases:
            with self.subTest(scope=scope):
                harness = Harness()
                harness.accept_start()
                setattr(harness.worker, f"_{scope}", lambda *args: (_ for _ in ()).throw(RuntimeError("private 0x123")))
                harness.submit()
                result = harness.wait_transaction()
                self.assertIs(result.reason, expected)
                self.assertNotIn("0x123", repr(result))
                harness.stop()
                harness.finish_stop()

        malformed = Harness()
        malformed.accept_start()
        malformed.worker._identity = lambda session: object()
        malformed.submit()
        result = malformed.wait_transaction()
        self.assertIs(result.reason, TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT)
        malformed.stop()
        malformed.finish_stop()

    def test_completion_clock_strict_type_bounds_and_exception_are_categorical(self) -> None:
        for value in (True, -1, (1 << 63), RuntimeError("private clock")):
            with self.subTest(value=type(value).__name__):
                harness = Harness()
                harness.accept_start()

                def completion(value: object = value) -> object:
                    if isinstance(value, Exception):
                        raise value
                    return value

                harness.worker._completion_clock = completion  # type: ignore[assignment]
                request = harness.submit(started_at_ns=100)
                result = harness.wait_transaction()
                self.assertEqual(result.completed_at_ns, request.started_at_ns)
                self.assertIs(result.reason, TargetLockMonitorReason.CLOCK_ERROR)
                self.assertIsNone(result.fact_state)
                harness.stop()
                harness.finish_stop()


class StopAndCleanupTests(unittest.TestCase):
    def test_stop_while_running_allows_bounded_finish_discards_result_and_closes(self) -> None:
        harness = Harness()
        harness.accept_start()
        entered = Event()
        release = Event()
        original = harness.observation_callable

        def blocking_observation(session: BuildValidationSession, verification: ReadPathVerificationResult) -> TargetLockObservationResult:
            entered.set()
            release.wait()
            return original(session, verification)

        harness.worker._observation = blocking_observation
        harness.submit()
        self.assertTrue(entered.wait(timeout=2))
        harness.stop()
        self.assertFalse(harness.worker.submit(_TransactionRequest(3, 7, 2, 101), harness.transaction_results.append))
        release.set()
        cleanup = harness.finish_stop()
        self.assertEqual(harness.transaction_results, [])
        self.assertEqual(harness.rpm_calls, 27)
        self.assertIs(cleanup.outcome, _CleanupOutcome.COMPLETED)
        self.assertEqual(harness.backend.close_calls, 1)

    def test_queued_stop_discards_pending_transaction_before_read_activity(self) -> None:
        harness = Harness()
        ready_loop_entered = Event()
        ready_loop_release = Event()
        original_ready_loop = harness.worker._run_ready_loop

        def gated_ready_loop() -> None:
            ready_loop_entered.set()
            ready_loop_release.wait()
            original_ready_loop()

        harness.worker._run_ready_loop = gated_ready_loop  # type: ignore[method-assign]
        harness.accept_start()
        self.assertTrue(ready_loop_entered.wait(timeout=2))
        harness.submit()
        harness.stop()
        ready_loop_release.set()
        cleanup = harness.finish_stop()
        self.assertEqual(harness.rpm_calls, 0)
        self.assertEqual(harness.transaction_results, [])
        self.assertIs(cleanup.outcome, _CleanupOutcome.COMPLETED)

    def test_transaction_delivery_failure_forces_private_cleanup_without_false_publication(self) -> None:
        harness = Harness()
        harness.accept_start()
        harness.dispatcher.accept = False
        harness.submit()
        harness.join_thread()
        self.assertEqual(harness.transaction_results, [])
        self.assertIs(harness.worker._state, _WorkerLifecycle.STOPPED)
        self.assertEqual(harness.backend.close_calls, 1)
        self.assertEqual(harness.backend.close_threads, [harness.worker._worker_thread])

    def test_cleanup_failure_duplicate_suppression_and_close_at_most_once(self) -> None:
        harness = Harness()
        harness.backend.close_error = RuntimeError("private close")
        harness.accept_start()
        request = harness.stop()
        self.assertFalse(harness.worker.stop(request, harness.cleanup_results.append))
        cleanup = harness.finish_stop()
        self.assertIs(cleanup.outcome, _CleanupOutcome.ERROR)
        self.assertEqual(harness.backend.close_calls, 1)
        self.assertFalse(harness.worker.stop(_CleanupRequest(5, 9), harness.cleanup_results.append))
        self.assertEqual(harness.dispatcher.calls, 2)

    def test_cleanup_delivery_failure_never_reports_false_success(self) -> None:
        harness = Harness()
        harness.accept_start()
        harness.dispatcher.accept = False
        harness.stop()
        harness.join_thread()
        self.assertEqual(harness.cleanup_results, [])
        self.assertIs(harness.worker._state, _WorkerLifecycle.STOPPED)
        self.assertEqual(harness.backend.close_calls, 1)

    def test_stop_before_new_submission_and_no_automatic_restart(self) -> None:
        harness = Harness()
        harness.accept_start()
        harness.stop()
        self.assertFalse(harness.worker.submit(_TransactionRequest(3, 7, 1, 100), harness.transaction_results.append))
        harness.finish_stop()
        self.assertFalse(harness.worker.start(_StartupRequest(4, 8), harness.startup_results.append))
        self.assertEqual(harness.thread_factory.calls, 1)


class StaticIsolationTests(unittest.TestCase):
    def test_module_has_no_forbidden_imports_destructor_sleep_poll_retry_or_native_selection(self) -> None:
        path = ROOT / "src" / "dragonsword_accessibility" / "services" / "target_lock_session_worker.py"
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imports = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imports.update(
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        )
        forbidden_imports = (
            "PySide6", "ctypes", "subprocess", "dragonsword_accessibility.app",
            "dragonsword_accessibility.engine", "services.input", "global_hotkeys",
            "windows_observation_lease", "windows_coordination", "qt_timer",
        )
        self.assertFalse(any(name.startswith(forbidden_imports) for name in imports))
        for forbidden in (
            "__del__", "sleep(", "Timer(", "timeout=", "poll", "retry",
            "ReadProcessMemory", "RegisterHotKey", "GetForegroundWindow",
            "SendInput", "capture", "OCR", "injection", "hook",
            "WindowsExecutableLocator", "WindowsHandleBackend", ".join(",
            "get_ident", "_thread_ident",
        ):
            self.assertNotIn(forbidden, source)

    def test_only_explicit_timing_and_monitor_adapters_construct_worker(self) -> None:
        production = ROOT / "src" / "dragonsword_accessibility"
        references: list[str] = []
        for path in production.rglob("*.py"):
            if path.name in {"target_lock_session_worker.py", "target_lock_monitor.py"}:
                continue
            text = path.read_text(encoding="utf-8")
            if "TargetLockSessionWorker" in text or "target_lock_session_worker" in text:
                references.append(path.relative_to(ROOT).as_posix())
        timing_path = (
            ROOT
            / "src"
            / "dragonsword_accessibility"
            / "services"
            / "target_lock_timing_measurement.py"
        )
        runtime_path = (
            ROOT
            / "src"
            / "dragonsword_accessibility"
            / "services"
            / "target_lock_monitor_runtime.py"
        )
        self.assertEqual(
            references,
            [
                "src/dragonsword_accessibility/services/target_lock_monitor_runtime.py",
                "src/dragonsword_accessibility/services/target_lock_timing_measurement.py",
            ],
        )
        for adapter_path in (runtime_path, timing_path):
            source = adapter_path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            direct_imports = [
                alias
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
                and node.module
                == "dragonsword_accessibility.services.target_lock_session_worker"
                for alias in node.names
                if alias.name == "TargetLockSessionWorker"
            ]
            direct_constructions = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "TargetLockSessionWorker"
            ]
            self.assertEqual(len(direct_imports), 1)
            self.assertEqual(len(direct_constructions), 1)
            for forbidden in (
                "importlib",
                "import_module",
                "getattr(",
                "exec(",
                "eval(",
                '"target_lock_" +',
                '"TargetLock" +',
            ):
                self.assertNotIn(forbidden, source)

        app_source = (
            ROOT / "src" / "dragonsword_accessibility" / "app.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("TargetLockSessionWorker", app_source)
        self.assertNotIn("target_lock_session_worker", app_source)


if __name__ == "__main__":
    unittest.main()
