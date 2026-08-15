"""Private one-shot timing adapter around the serialized P4 worker.

The adapter accepts one P4 transaction terminal result, freezes only sanitized
timing state, and notifies its control owner. It cannot begin P4 cleanup until
that owner separately authorizes cleanup after revoking the P2 lease.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
import json
from threading import Thread, current_thread
from typing import Protocol

from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    BuildValidationSession,
)
from dragonsword_accessibility.memory.read_path import ReadPathVerificationResult
from dragonsword_accessibility.models import (
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockObservationResult,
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
)


_MAX_SAFE_INTEGER = (1 << 63) - 1
_MONITOR_GENERATION = 1
_SESSION_GENERATION = 1
_TRANSACTION_GENERATION = 1
_NO_DELIVERY = object()


def _bounded_integer(name: str, value: object) -> int:
    if type(value) is not int or value < 0 or value > _MAX_SAFE_INTEGER:
        raise ValueError(f"{name} must be a non-negative bounded integer")
    return value


class _PreparedTargetState(str, Enum):
    ABSENT = "absent"
    PRESENT = "present"


class _TimingTransactionOutcome(str, Enum):
    TARGET_ABSENT = "target_absent"
    TARGET_PRESENT = "target_present"


class _TimingWorkerCleanup(str, Enum):
    COMPLETED = "completed"
    ERROR = "error"


class _TimingLeaseRelease(str, Enum):
    RELEASED = "released"
    ERROR = "error"


class _TimingFailure(str, Enum):
    STARTUP_REFUSED = "startup_refused"
    TRANSACTION_REFUSED = "transaction_refused"
    TRANSACTION_FAILED = "transaction_failed"
    PREPARED_STATE_MISMATCH = "prepared_state_mismatch"
    CLOCK_ERROR = "clock_error"
    MALFORMED_RESULT = "malformed_result"
    CALLBACK_ERROR = "callback_error"
    CLEANUP_ERROR = "cleanup_error"
    DELIVERY_ERROR = "delivery_error"
    STOP_REQUESTED = "stop_requested"


@dataclass(frozen=True)
class _TimingDurations:
    full_transaction_ns: int
    request_to_first_operation_ns: int
    identity_precheck_ns: int
    foreground_precheck_ns: int
    read_path_ns: int
    target_observation_ns: int
    foreground_post_read_ns: int
    identity_revalidation_ns: int
    foreground_final_ns: int

    def __post_init__(self) -> None:
        values = (
            ("full_transaction_ns", self.full_transaction_ns),
            ("request_to_first_operation_ns", self.request_to_first_operation_ns),
            ("identity_precheck_ns", self.identity_precheck_ns),
            ("foreground_precheck_ns", self.foreground_precheck_ns),
            ("read_path_ns", self.read_path_ns),
            ("target_observation_ns", self.target_observation_ns),
            ("foreground_post_read_ns", self.foreground_post_read_ns),
            ("identity_revalidation_ns", self.identity_revalidation_ns),
            ("foreground_final_ns", self.foreground_final_ns),
        )
        for name, value in values:
            _bounded_integer(name, value)
        bounded_inside_full = (
            self.request_to_first_operation_ns
            + self.identity_precheck_ns
            + self.foreground_precheck_ns
            + self.read_path_ns
            + self.target_observation_ns
            + self.foreground_post_read_ns
            + self.identity_revalidation_ns
            + self.foreground_final_ns
        )
        if bounded_inside_full > self.full_transaction_ns:
            raise ValueError("timing phases do not fit inside the full transaction")


@dataclass(frozen=True)
class _PendingTimingResult:
    prepared_state: _PreparedTargetState
    transaction_outcome: _TimingTransactionOutcome
    durations: _TimingDurations

    def __post_init__(self) -> None:
        if type(self.prepared_state) is not _PreparedTargetState:
            raise TypeError("prepared_state is malformed")
        if type(self.transaction_outcome) is not _TimingTransactionOutcome:
            raise TypeError("transaction_outcome is malformed")
        if type(self.durations) is not _TimingDurations:
            raise TypeError("durations are malformed")
        expected = {
            _PreparedTargetState.ABSENT: _TimingTransactionOutcome.TARGET_ABSENT,
            _PreparedTargetState.PRESENT: _TimingTransactionOutcome.TARGET_PRESENT,
        }[self.prepared_state]
        if self.transaction_outcome is not expected:
            raise ValueError("transaction outcome does not match prepared state")


@dataclass(frozen=True)
class _TimingTerminalNotification:
    generation: int
    failure: _TimingFailure | None

    def __post_init__(self) -> None:
        _bounded_integer("generation", self.generation)
        if self.failure is not None and type(self.failure) is not _TimingFailure:
            raise TypeError("failure is malformed")


@dataclass(frozen=True)
class _TimingCleanupResult:
    generation: int
    worker_cleanup: _TimingWorkerCleanup
    failure: _TimingFailure | None

    def __post_init__(self) -> None:
        _bounded_integer("generation", self.generation)
        if type(self.worker_cleanup) is not _TimingWorkerCleanup:
            raise TypeError("worker_cleanup is malformed")
        if self.failure is not None and type(self.failure) is not _TimingFailure:
            raise TypeError("failure is malformed")


@dataclass(frozen=True)
class _TargetLockTimingRecord:
    prepared_state: _PreparedTargetState
    transaction_outcome: _TimingTransactionOutcome
    full_transaction_ns: int
    request_to_first_operation_ns: int
    identity_precheck_ns: int
    foreground_precheck_ns: int
    read_path_ns: int
    target_observation_ns: int
    foreground_post_read_ns: int
    identity_revalidation_ns: int
    foreground_final_ns: int
    worker_cleanup: _TimingWorkerCleanup
    lease_release: _TimingLeaseRelease

    def __post_init__(self) -> None:
        if type(self.prepared_state) is not _PreparedTargetState:
            raise TypeError("prepared_state is malformed")
        if type(self.transaction_outcome) is not _TimingTransactionOutcome:
            raise TypeError("transaction_outcome is malformed")
        if type(self.worker_cleanup) is not _TimingWorkerCleanup:
            raise TypeError("worker_cleanup is malformed")
        if type(self.lease_release) is not _TimingLeaseRelease:
            raise TypeError("lease_release is malformed")
        expected = {
            _PreparedTargetState.ABSENT: _TimingTransactionOutcome.TARGET_ABSENT,
            _PreparedTargetState.PRESENT: _TimingTransactionOutcome.TARGET_PRESENT,
        }[self.prepared_state]
        if self.transaction_outcome is not expected:
            raise ValueError("transaction outcome does not match prepared state")
        if self.worker_cleanup is not _TimingWorkerCleanup.COMPLETED:
            raise ValueError("a final timing record requires completed worker cleanup")
        if self.lease_release is not _TimingLeaseRelease.RELEASED:
            raise ValueError("a final timing record requires exact lease release")
        _TimingDurations(
            self.full_transaction_ns,
            self.request_to_first_operation_ns,
            self.identity_precheck_ns,
            self.foreground_precheck_ns,
            self.read_path_ns,
            self.target_observation_ns,
            self.foreground_post_read_ns,
            self.identity_revalidation_ns,
            self.foreground_final_ns,
        )

    @classmethod
    def from_pending(
        cls,
        pending: _PendingTimingResult,
        worker_cleanup: _TimingWorkerCleanup,
        lease_release: _TimingLeaseRelease,
    ) -> "_TargetLockTimingRecord":
        if type(pending) is not _PendingTimingResult:
            raise TypeError("pending result is malformed")
        durations = pending.durations
        return cls(
            pending.prepared_state,
            pending.transaction_outcome,
            durations.full_transaction_ns,
            durations.request_to_first_operation_ns,
            durations.identity_precheck_ns,
            durations.foreground_precheck_ns,
            durations.read_path_ns,
            durations.target_observation_ns,
            durations.foreground_post_read_ns,
            durations.identity_revalidation_ns,
            durations.foreground_final_ns,
            worker_cleanup,
            lease_release,
        )

    def to_json(self) -> str:
        return json.dumps(
            {
                "foreground_final_ns": self.foreground_final_ns,
                "foreground_post_read_ns": self.foreground_post_read_ns,
                "foreground_precheck_ns": self.foreground_precheck_ns,
                "full_transaction_ns": self.full_transaction_ns,
                "identity_precheck_ns": self.identity_precheck_ns,
                "identity_revalidation_ns": self.identity_revalidation_ns,
                "lease_release": self.lease_release.value,
                "prepared_state": self.prepared_state.value,
                "read_path_ns": self.read_path_ns,
                "request_to_first_operation_ns": self.request_to_first_operation_ns,
                "target_observation_ns": self.target_observation_ns,
                "transaction_outcome": self.transaction_outcome.value,
                "worker_cleanup": self.worker_cleanup.value,
            },
            sort_keys=True,
            separators=(",", ":"),
        )


class _Worker(Protocol):
    def start(self, request: _StartupRequest, callback: Callable[[object], None]) -> bool: ...
    def submit(self, request: _TransactionRequest, callback: Callable[[object], None]) -> bool: ...
    def stop(self, request: _CleanupRequest, callback: Callable[[object], None]) -> bool: ...


class _TimingTrace:
    _EXPECTED = (
        "identity_precheck_before",
        "identity_precheck_after",
        "foreground_precheck_before",
        "foreground_precheck_after",
        "read_path_before",
        "read_path_after",
        "target_observation_before",
        "target_observation_after",
        "foreground_post_read_before",
        "foreground_post_read_after",
        "identity_revalidation_before",
        "identity_revalidation_after",
        "foreground_final_before",
        "foreground_final_after",
        "completion",
    )

    def __init__(self, clock: Callable[[], int]) -> None:
        self._clock = clock
        self._started_at_ns: int | None = None
        self._samples: dict[str, int] = {}
        self._next = 0

    def begin(self) -> int:
        if self._started_at_ns is not None or self._samples:
            raise ValueError("timing trace already began")
        self._started_at_ns = self._read_clock()
        return self._started_at_ns

    def sample(self, boundary: str) -> int:
        if self._started_at_ns is None:
            raise ValueError("timing trace has not begun")
        if self._next >= len(self._EXPECTED) or boundary != self._EXPECTED[self._next]:
            raise ValueError("timing boundary is duplicate or out of order")
        value = self._read_clock()
        prior = (
            self._started_at_ns
            if self._next == 0
            else self._samples[self._EXPECTED[self._next - 1]]
        )
        if value < prior:
            raise ValueError("monotonic clock rewound")
        self._samples[boundary] = value
        self._next += 1
        return value

    def durations(self, completed_at_ns: object) -> _TimingDurations:
        if self._started_at_ns is None or self._next != len(self._EXPECTED):
            raise ValueError("timing trace is incomplete")
        completed = _bounded_integer("completed_at_ns", completed_at_ns)
        if completed != self._samples["completion"]:
            raise ValueError("completion boundary is incoherent")

        def duration(start: int, end: int) -> int:
            if end < start:
                raise ValueError("timing boundaries are out of order")
            return _bounded_integer("duration", end - start)

        sample = self._samples
        return _TimingDurations(
            duration(self._started_at_ns, sample["completion"]),
            duration(self._started_at_ns, sample["identity_precheck_before"]),
            duration(sample["identity_precheck_before"], sample["identity_precheck_after"]),
            duration(sample["foreground_precheck_before"], sample["foreground_precheck_after"]),
            duration(sample["read_path_before"], sample["read_path_after"]),
            duration(sample["target_observation_before"], sample["target_observation_after"]),
            duration(sample["foreground_post_read_before"], sample["foreground_post_read_after"]),
            duration(sample["identity_revalidation_before"], sample["identity_revalidation_after"]),
            duration(sample["foreground_final_before"], sample["foreground_final_after"]),
        )

    def _read_clock(self) -> int:
        return _bounded_integer("monotonic clock", self._clock())


class TargetLockTimingMeasurement:
    """Accept one terminal result, then await owner-authorized P4 cleanup."""

    def __init__(
        self,
        *,
        prepared_state: _PreparedTargetState,
        profile: BuildProfile,
        thread_factory: Callable[[Callable[[], None]], Thread],
        session_factory: Callable[[BuildProfile], BuildValidationSession],
        identity_factory: Callable[[], Callable[[BuildValidationSession], _IdentityCheckResult]],
        foreground_factory: Callable[[], Callable[[BuildValidationSession], _ForegroundCheckResult]],
        read_path_factory: Callable[[], Callable[[BuildValidationSession], ReadPathVerificationResult]],
        observation_factory: Callable[[], Callable[[BuildValidationSession, ReadPathVerificationResult], TargetLockObservationResult]],
        monotonic_clock: Callable[[], int],
        control_dispatcher: Callable[[Callable[[], None]], bool],
        worker_factory: Callable[..., _Worker] | None = None,
    ) -> None:
        if type(prepared_state) is not _PreparedTargetState:
            raise TypeError("prepared_state must be explicit")
        if type(profile) is not BuildProfile:
            raise TypeError("profile must be an exact BuildProfile")
        dependencies = (
            thread_factory,
            session_factory,
            identity_factory,
            foreground_factory,
            read_path_factory,
            observation_factory,
            monotonic_clock,
            control_dispatcher,
        )
        if not all(callable(value) for value in dependencies):
            raise TypeError("all timing dependencies must be callable")
        if worker_factory is not None and not callable(worker_factory):
            raise TypeError("worker factory is malformed")

        self._prepared_state = prepared_state
        self._dispatcher = control_dispatcher
        self._control_thread = current_thread()
        self._trace = _TimingTrace(monotonic_clock)
        self._identity_calls = 0
        self._foreground_calls = 0
        self._started = False
        self._start_call_active = False
        self._submit_call_active = False
        self._stop_call_active = False
        self._worker_started = False
        self._startup_consumed = False
        self._transaction_consumed = False
        self._terminal_accepted = False
        self._terminal_delivered = False
        self._terminal_dispatch_active = False
        self._terminal_dispatch_queued = False
        self._cleanup_authorized = False
        self._cleanup_consumed = False
        self._cleanup_delivered = False
        self._cleanup_buffer: object = _NO_DELIVERY
        self._worker_factory_active = False
        self._worker_start_attempted = False
        self._worker_stop_attempted = False
        self._termination_consumed = False
        self._termination_delivery_active = False
        self._worker_crashed = False
        self._tracked_thread: Thread | None = None
        self._pending: _PendingTimingResult | None = None
        self._failure: _TimingFailure | None = None
        self._cleanup: _TimingWorkerCleanup | None = None
        self._pending_taken = False
        self._terminal_callback: Callable[[_TimingTerminalNotification], None] | None = None
        self._cleanup_callback: Callable[[_TimingCleanupResult], None] | None = None
        self._terminal_callback_failed: Callable[[], None] | None = None

        def timed_identity_factory() -> Callable[[BuildValidationSession], _IdentityCheckResult]:
            operation = identity_factory()
            if not callable(operation):
                raise TypeError("identity operation is malformed")

            def timed(session: BuildValidationSession) -> _IdentityCheckResult:
                self._identity_calls += 1
                phase = "identity_precheck" if self._identity_calls == 1 else "identity_revalidation"
                self._trace.sample(f"{phase}_before")
                try:
                    return operation(session)
                finally:
                    self._trace.sample(f"{phase}_after")

            return timed

        def timed_foreground_factory() -> Callable[[BuildValidationSession], _ForegroundCheckResult]:
            operation = foreground_factory()
            if not callable(operation):
                raise TypeError("foreground operation is malformed")

            def timed(session: BuildValidationSession) -> _ForegroundCheckResult:
                self._foreground_calls += 1
                phase = {
                    1: "foreground_precheck",
                    2: "foreground_post_read",
                    3: "foreground_final",
                }.get(self._foreground_calls)
                if phase is None:
                    raise ValueError("foreground call count is incoherent")
                self._trace.sample(f"{phase}_before")
                try:
                    return operation(session)
                finally:
                    self._trace.sample(f"{phase}_after")

            return timed

        def timed_read_path_factory() -> Callable[[BuildValidationSession], ReadPathVerificationResult]:
            operation = read_path_factory()
            if not callable(operation):
                raise TypeError("read-path operation is malformed")

            def timed(session: BuildValidationSession) -> ReadPathVerificationResult:
                self._trace.sample("read_path_before")
                try:
                    return operation(session)
                finally:
                    self._trace.sample("read_path_after")

            return timed

        def timed_observation_factory() -> Callable[[BuildValidationSession, ReadPathVerificationResult], TargetLockObservationResult]:
            operation = observation_factory()
            if not callable(operation):
                raise TypeError("target observation is malformed")

            def timed(
                session: BuildValidationSession,
                verification: ReadPathVerificationResult,
            ) -> TargetLockObservationResult:
                self._trace.sample("target_observation_before")
                try:
                    return operation(session, verification)
                finally:
                    self._trace.sample("target_observation_after")

            return timed

        def completion_clock() -> int:
            return self._trace.sample("completion")

        def tracked_thread_factory(target: Callable[[], None]) -> Thread:
            def run() -> None:
                try:
                    target()
                except Exception:
                    self._worker_crashed = True
                finally:
                    self._dispatch_termination()

            thread = thread_factory(run)
            if isinstance(thread, Thread):
                self._tracked_thread = thread
            return thread

        self._worker_arguments = {
            "profile": profile,
            "thread_factory": tracked_thread_factory,
            "session_factory": session_factory,
            "identity_factory": timed_identity_factory,
            "foreground_factory": timed_foreground_factory,
            "read_path_factory": timed_read_path_factory,
            "observation_factory": timed_observation_factory,
            "completion_clock": completion_clock,
            "control_dispatcher": control_dispatcher,
        }
        self._worker_factory = worker_factory
        self._worker: _Worker | None = None

    def start(
        self,
        terminal_callback: Callable[[_TimingTerminalNotification], None],
        cleanup_callback: Callable[[_TimingCleanupResult], None],
        terminal_callback_failed: Callable[[], None],
    ) -> bool:
        if (
            current_thread() is not self._control_thread
            or self._started
            or not callable(terminal_callback)
            or not callable(cleanup_callback)
            or not callable(terminal_callback_failed)
        ):
            return False
        self._started = True
        self._terminal_callback = terminal_callback
        self._cleanup_callback = cleanup_callback
        self._terminal_callback_failed = terminal_callback_failed
        constructed = self._construct_worker()
        if self._cleanup_authorized:
            if self._worker is None:
                self._complete_no_worker_cleanup()
            elif not self._worker_stop_attempted:
                self._stop_worker_for_cleanup()
            return False
        if not constructed:
            self._accept_terminal(_TimingFailure.STARTUP_REFUSED, deliver=False)
            return False
        worker = self._worker
        assert worker is not None
        self._worker_start_attempted = True
        self._start_call_active = True
        try:
            accepted = worker.start(
                _StartupRequest(_MONITOR_GENERATION, _SESSION_GENERATION),
                self._startup_callback,
            )
        except Exception:
            accepted = False
        finally:
            self._start_call_active = False
        self._worker_started = accepted is True
        if self._cleanup_authorized:
            self._settle_cleanup_after_start()
            return False
        if accepted is not True:
            self._accept_terminal(_TimingFailure.STARTUP_REFUSED, deliver=False)
            return False
        if self._terminal_accepted and not self._terminal_delivered:
            self._deliver_terminal()
        return True

    def _construct_worker(self) -> bool:
        """Construct the side-effect-free P4 owner only after this adapter is retained."""

        if self._worker is not None or self._worker_factory_active:
            return False
        self._worker_factory_active = True
        try:
            if self._worker_factory is None:
                worker: _Worker = TargetLockSessionWorker(**self._worker_arguments)
            else:
                worker = self._worker_factory(**self._worker_arguments)
            self._worker = worker
            methods = (worker.start, worker.submit, worker.stop)
        except Exception:
            return False
        finally:
            self._worker_factory_active = False
        return all(callable(method) for method in methods)

    def authorize_cleanup(self) -> bool:
        """Authorize the sole P4 stop only after the caller has stopped P2."""

        if (
            current_thread() is not self._control_thread
            or not self._started
            or self._cleanup_authorized
            or self._cleanup_delivered
        ):
            return False
        self._cleanup_authorized = True
        if not self._terminal_accepted:
            self._failure = _TimingFailure.STOP_REQUESTED
            self._pending = None
        if self._worker_factory_active:
            return True
        worker = self._worker
        if worker is None:
            self._complete_no_worker_cleanup()
            return True
        return self._stop_worker_for_cleanup()

    def _complete_no_worker_cleanup(self) -> None:
        self._cleanup = _TimingWorkerCleanup.COMPLETED
        self._termination_consumed = True
        self._deliver_cleanup_if_complete()

    def _stop_worker_for_cleanup(self) -> bool:
        if self._worker_stop_attempted:
            return False
        self._worker_stop_attempted = True
        worker = self._worker
        if worker is None:
            self._complete_no_worker_cleanup()
            return True
        self._stop_call_active = True
        try:
            stop_method = worker.stop
            if not callable(stop_method):
                raise TypeError("worker stop is malformed")
            accepted = stop_method(
                _CleanupRequest(_MONITOR_GENERATION, _SESSION_GENERATION),
                self._worker_cleanup_callback,
            )
        except Exception:
            accepted = False
        finally:
            self._stop_call_active = False
        no_worker_thread = (
            not self._start_call_active
            and not self._worker_started
            and (
                self._tracked_thread is None
                or (
                    self._tracked_thread.ident is None
                    and not self._tracked_thread.is_alive()
                )
            )
        )
        if no_worker_thread:
            self._termination_consumed = True
        buffered = self._cleanup_buffer
        self._cleanup_buffer = _NO_DELIVERY
        if buffered is not _NO_DELIVERY:
            self._consume_worker_cleanup(buffered)
        if accepted is not True:
            if (
                no_worker_thread
                and self._worker_start_attempted
                and buffered is _NO_DELIVERY
            ):
                self._cleanup = _TimingWorkerCleanup.COMPLETED
                self._deliver_cleanup_if_complete()
                return True
            self._cleanup = _TimingWorkerCleanup.ERROR
            self._failure = _TimingFailure.CLEANUP_ERROR
            if not self._worker_started:
                self._termination_consumed = True
            self._deliver_cleanup_if_complete()
            return False
        if (
            no_worker_thread
            and not self._worker_start_attempted
            and buffered is _NO_DELIVERY
        ):
            self._cleanup = _TimingWorkerCleanup.COMPLETED
            self._deliver_cleanup_if_complete()
        return True

    def _settle_cleanup_after_start(self) -> None:
        thread = self._tracked_thread
        if (
            self._cleanup_delivered
            or self._worker_started
            or (
                thread is not None
                and (thread.ident is not None or thread.is_alive())
            )
        ):
            return
        self._termination_consumed = True
        if self._cleanup is None:
            self._cleanup = _TimingWorkerCleanup.COMPLETED
        self._deliver_cleanup_if_complete()

    def take_pending_result(self) -> _PendingTimingResult | None:
        if (
            current_thread() is not self._control_thread
            or not self._cleanup_delivered
            or self._cleanup is not _TimingWorkerCleanup.COMPLETED
            or self._failure is not None
            or self._pending_taken
            or self._pending is None
        ):
            return None
        self._pending_taken = True
        return self._pending

    def _startup_callback(self, result: object) -> None:
        if self._cleanup_authorized:
            return
        if (
            current_thread() is not self._control_thread
            or self._start_call_active
            or self._startup_consumed
        ):
            self._accept_terminal(_TimingFailure.CALLBACK_ERROR)
            return
        self._startup_consumed = True
        if (
            type(result) is not _StartupResult
            or result.monitor_generation != _MONITOR_GENERATION
            or result.session_generation != _SESSION_GENERATION
            or result.reason is not TargetLockMonitorReason.WAITING
        ):
            self._accept_terminal(_TimingFailure.MALFORMED_RESULT)
            return
        try:
            started_at_ns = self._trace.begin()
            request = _TransactionRequest(
                _MONITOR_GENERATION,
                _SESSION_GENERATION,
                _TRANSACTION_GENERATION,
                started_at_ns,
            )
            self._submit_call_active = True
            accepted = self._worker.submit(request, self._transaction_callback)
        except Exception:
            accepted = False
        finally:
            self._submit_call_active = False
        if accepted is not True:
            self._accept_terminal(_TimingFailure.TRANSACTION_REFUSED)

    def _transaction_callback(self, result: object) -> None:
        if self._cleanup_authorized:
            return
        if (
            current_thread() is not self._control_thread
            or self._submit_call_active
            or self._transaction_consumed
            or self._terminal_accepted
        ):
            self._accept_terminal(_TimingFailure.CALLBACK_ERROR)
            return
        self._transaction_consumed = True
        if (
            type(result) is not _TransactionResult
            or result.monitor_generation != _MONITOR_GENERATION
            or result.session_generation != _SESSION_GENERATION
            or result.transaction_generation != _TRANSACTION_GENERATION
        ):
            self._accept_terminal(_TimingFailure.MALFORMED_RESULT)
            return
        outcome = {
            (TargetLockMonitorReason.TARGET_ABSENT, TargetLockFactState.ABSENT): _TimingTransactionOutcome.TARGET_ABSENT,
            (TargetLockMonitorReason.TARGET_PRESENT, TargetLockFactState.PRESENT): _TimingTransactionOutcome.TARGET_PRESENT,
        }.get((result.reason, result.fact_state))
        if outcome is None:
            failure = (
                _TimingFailure.CLOCK_ERROR
                if result.reason is TargetLockMonitorReason.CLOCK_ERROR
                else _TimingFailure.TRANSACTION_FAILED
            )
            self._accept_terminal(failure)
            return
        expected = {
            _PreparedTargetState.ABSENT: _TimingTransactionOutcome.TARGET_ABSENT,
            _PreparedTargetState.PRESENT: _TimingTransactionOutcome.TARGET_PRESENT,
        }[self._prepared_state]
        if outcome is not expected:
            self._accept_terminal(_TimingFailure.PREPARED_STATE_MISMATCH)
            return
        try:
            durations = self._trace.durations(result.completed_at_ns)
            self._pending = _PendingTimingResult(
                self._prepared_state,
                outcome,
                durations,
            )
        except Exception:
            self._accept_terminal(_TimingFailure.CLOCK_ERROR)
            return
        self._accept_terminal(None)

    def _accept_terminal(
        self,
        failure: _TimingFailure | None,
        *,
        deliver: bool = True,
    ) -> None:
        if self._cleanup_authorized:
            return
        if self._terminal_accepted:
            self._failure = _TimingFailure.CALLBACK_ERROR
            self._pending = None
            return
        self._terminal_accepted = True
        self._failure = failure
        if failure is not None:
            self._pending = None
        if deliver and not self._start_call_active and not self._submit_call_active:
            if current_thread() is self._control_thread:
                self._deliver_terminal()
            else:
                self._dispatch_terminal()

    def _dispatch_terminal(self) -> None:
        if self._terminal_dispatch_queued or self._terminal_delivered:
            return
        self._terminal_dispatch_queued = True
        self._terminal_dispatch_active = True

        def deliver() -> None:
            if (
                self._terminal_dispatch_active
                or current_thread() is not self._control_thread
                or self._terminal_delivered
            ):
                self._failure = _TimingFailure.DELIVERY_ERROR
                self._pending = None
                return
            self._deliver_terminal()

        try:
            accepted = self._dispatcher(deliver)
        except Exception:
            accepted = False
        self._terminal_dispatch_active = False
        if accepted is not True:
            self._failure = _TimingFailure.DELIVERY_ERROR
            self._pending = None

    def _deliver_terminal(self) -> None:
        if self._terminal_delivered or not self._terminal_accepted:
            return
        self._terminal_delivered = True
        callback = self._terminal_callback
        failed_callback = self._terminal_callback_failed
        if callback is None or failed_callback is None:
            self._failure = _TimingFailure.DELIVERY_ERROR
            self._pending = None
            return
        notification = _TimingTerminalNotification(
            _TRANSACTION_GENERATION,
            self._failure,
        )
        try:
            callback(notification)
        except Exception:
            self._failure = _TimingFailure.DELIVERY_ERROR
            self._pending = None
            try:
                failed_callback()
            except Exception:
                pass

    def _worker_cleanup_callback(self, result: object) -> None:
        if self._stop_call_active:
            if self._cleanup_buffer is _NO_DELIVERY:
                self._cleanup_buffer = result
            else:
                self._cleanup = _TimingWorkerCleanup.ERROR
                self._failure = _TimingFailure.CALLBACK_ERROR
                self._pending = None
            return
        self._consume_worker_cleanup(result)

    def _consume_worker_cleanup(self, result: object) -> None:
        if self._cleanup_consumed:
            self._cleanup = _TimingWorkerCleanup.ERROR
            self._failure = _TimingFailure.CALLBACK_ERROR
            self._pending = None
            self._deliver_cleanup_if_complete()
            return
        self._cleanup_consumed = True
        valid = (
            current_thread() is self._control_thread
            and not self._stop_call_active
            and type(result) is _CleanupResult
            and result.monitor_generation == _MONITOR_GENERATION
            and result.session_generation == _SESSION_GENERATION
            and type(result.outcome) is _CleanupOutcome
        )
        self._cleanup = (
            _TimingWorkerCleanup.COMPLETED
            if valid and result.outcome is _CleanupOutcome.COMPLETED
            else _TimingWorkerCleanup.ERROR
        )
        if self._cleanup is _TimingWorkerCleanup.ERROR:
            self._failure = _TimingFailure.CLEANUP_ERROR
            self._pending = None
        self._deliver_cleanup_if_complete()

    def _dispatch_termination(self) -> None:
        self._termination_delivery_active = True

        def deliver() -> None:
            if (
                self._termination_delivery_active
                or current_thread() is not self._control_thread
                or self._termination_consumed
            ):
                self._cleanup = _TimingWorkerCleanup.ERROR
                self._failure = _TimingFailure.CALLBACK_ERROR
                self._pending = None
                return
            self._termination_consumed = True
            if self._worker_crashed and self._failure is None:
                self._failure = _TimingFailure.TRANSACTION_FAILED
                self._pending = None
            if not self._terminal_accepted and not self._cleanup_authorized:
                self._accept_terminal(_TimingFailure.TRANSACTION_FAILED)
            self._deliver_cleanup_if_complete()

        try:
            accepted = self._dispatcher(deliver)
        except Exception:
            accepted = False
        self._termination_delivery_active = False
        if accepted is not True:
            self._cleanup = _TimingWorkerCleanup.ERROR
            self._failure = _TimingFailure.DELIVERY_ERROR
            self._pending = None

    def _deliver_cleanup_if_complete(self) -> None:
        if (
            not self._cleanup_authorized
            or self._cleanup_delivered
            or not self._termination_consumed
            or self._cleanup is None
        ):
            return
        self._cleanup_delivered = True
        callback = self._cleanup_callback
        if callback is None:
            self._failure = _TimingFailure.DELIVERY_ERROR
            self._pending = None
            return
        result = _TimingCleanupResult(
            _SESSION_GENERATION,
            self._cleanup,
            self._failure,
        )
        try:
            callback(result)
        except Exception:
            self._failure = _TimingFailure.DELIVERY_ERROR
            self._pending = None


def parse_prepared_target_state(value: object) -> _PreparedTargetState:
    if type(value) is not str:
        raise ValueError("prepared target state is required")
    try:
        return _PreparedTargetState(value)
    except ValueError:
        raise ValueError("prepared target state is invalid") from None
