"""Injected serialized worker/session foundation for synthetic P4 validation.

The worker selects no platform, profile path, timer, scheduler, foreground,
reader, observation, UI, automation, or input implementation.  All such
capabilities are injected, constructed on the worker thread, and remain there.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from threading import Condition, Lock, Thread, current_thread
from typing import Protocol

from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    BuildValidationResult,
    BuildValidationSession,
    ExecutableIdentity,
    ValidationReason,
)
from dragonsword_accessibility.memory.process import OwnedReadOnlyProcess
from dragonsword_accessibility.memory.read_path import ReadPathVerificationResult
from dragonsword_accessibility.models import (
    BuildValidationState,
    ReadPathVerificationState,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockObservationReason,
    TargetLockObservationResult,
    TargetLockObservationState,
)


_MAX_SAFE_INTEGER = (1 << 63) - 1


def _bounded_integer(name: str, value: object) -> int:
    if type(value) is not int or value < 0 or value > _MAX_SAFE_INTEGER:
        raise ValueError(f"{name} must be a non-negative bounded integer")
    return value


class _WorkerLifecycle(str, Enum):
    CREATED = "created"
    STARTING = "starting"
    READY = "ready"
    BUSY = "busy"
    STOPPING = "stopping"
    STOPPED = "stopped"


class _CleanupOutcome(str, Enum):
    COMPLETED = "completed"
    ERROR = "error"


class _IdentityCheckOutcome(str, Enum):
    STABLE = "stable"
    CHANGED = "changed"
    PROCESS_EXIT = "process_exit"
    REFUSED = "refused"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


class _ForegroundCheckOutcome(str, Enum):
    MATCHED = "matched"
    MISMATCH = "mismatch"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


@dataclass(frozen=True)
class _StartupRequest:
    monitor_generation: int
    session_generation: int

    def __post_init__(self) -> None:
        _bounded_integer("monitor_generation", self.monitor_generation)
        _bounded_integer("session_generation", self.session_generation)


@dataclass(frozen=True)
class _StartupResult:
    monitor_generation: int
    session_generation: int
    reason: TargetLockMonitorReason

    def __post_init__(self) -> None:
        _bounded_integer("monitor_generation", self.monitor_generation)
        _bounded_integer("session_generation", self.session_generation)
        if type(self.reason) is not TargetLockMonitorReason:
            raise TypeError("reason must be a TargetLockMonitorReason")
        if self.reason not in _STARTUP_REASONS:
            raise ValueError("reason is not a startup result")


@dataclass(frozen=True)
class _TransactionRequest:
    monitor_generation: int
    session_generation: int
    transaction_generation: int
    started_at_ns: int

    def __post_init__(self) -> None:
        _bounded_integer("monitor_generation", self.monitor_generation)
        _bounded_integer("session_generation", self.session_generation)
        _bounded_integer("transaction_generation", self.transaction_generation)
        _bounded_integer("started_at_ns", self.started_at_ns)


@dataclass(frozen=True)
class _TransactionResult:
    monitor_generation: int
    session_generation: int
    transaction_generation: int
    completed_at_ns: int
    reason: TargetLockMonitorReason
    fact_state: TargetLockFactState | None

    def __post_init__(self) -> None:
        _bounded_integer("monitor_generation", self.monitor_generation)
        _bounded_integer("session_generation", self.session_generation)
        _bounded_integer("transaction_generation", self.transaction_generation)
        _bounded_integer("completed_at_ns", self.completed_at_ns)
        if type(self.reason) is not TargetLockMonitorReason:
            raise TypeError("reason must be a TargetLockMonitorReason")
        expected = _FACT_REASONS.get(self.reason)
        if expected is not None:
            if self.fact_state is not expected:
                raise ValueError("fact_state is not coherent with reason")
        elif self.fact_state is not None or self.reason not in _TRANSACTION_REASONS:
            raise ValueError("reason is not a coherent transaction result")


@dataclass(frozen=True)
class _CleanupRequest:
    monitor_generation: int
    session_generation: int

    def __post_init__(self) -> None:
        _bounded_integer("monitor_generation", self.monitor_generation)
        _bounded_integer("session_generation", self.session_generation)


@dataclass(frozen=True)
class _CleanupResult:
    monitor_generation: int
    session_generation: int
    outcome: _CleanupOutcome

    def __post_init__(self) -> None:
        _bounded_integer("monitor_generation", self.monitor_generation)
        _bounded_integer("session_generation", self.session_generation)
        if type(self.outcome) is not _CleanupOutcome:
            raise TypeError("outcome must be a _CleanupOutcome")


@dataclass(frozen=True)
class _IdentityCheckResult:
    outcome: _IdentityCheckOutcome

    def __post_init__(self) -> None:
        if type(self.outcome) is not _IdentityCheckOutcome:
            raise TypeError("outcome must be a _IdentityCheckOutcome")


@dataclass(frozen=True)
class _ForegroundCheckResult:
    outcome: _ForegroundCheckOutcome

    def __post_init__(self) -> None:
        if type(self.outcome) is not _ForegroundCheckOutcome:
            raise TypeError("outcome must be a _ForegroundCheckOutcome")


_STARTUP_REASONS = frozenset(
    {
        TargetLockMonitorReason.WAITING,
        TargetLockMonitorReason.VALIDATION_REFUSED,
        TargetLockMonitorReason.UNSUPPORTED_PLATFORM,
        TargetLockMonitorReason.PROCESS_EXIT,
        TargetLockMonitorReason.VALIDATION_ERROR,
        TargetLockMonitorReason.WORKER_CREATION_FAILED,
        TargetLockMonitorReason.WORKER_ERROR,
        TargetLockMonitorReason.DELIVERY_ERROR,
        TargetLockMonitorReason.CLEANUP_ERROR,
        TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT,
    }
)

_FACT_REASONS = {
    TargetLockMonitorReason.TARGET_PRESENT: TargetLockFactState.PRESENT,
    TargetLockMonitorReason.TARGET_ABSENT: TargetLockFactState.ABSENT,
}

_TRANSACTION_REASONS = frozenset(
    set(_FACT_REASONS)
    | {
        TargetLockMonitorReason.EVIDENCE_CHANGED,
        TargetLockMonitorReason.OBSERVATION_UNAVAILABLE,
        TargetLockMonitorReason.FOREGROUND_MISMATCH,
        TargetLockMonitorReason.FOREGROUND_UNAVAILABLE,
        TargetLockMonitorReason.IDENTITY_CHANGED,
        TargetLockMonitorReason.IDENTITY_REFUSED,
        TargetLockMonitorReason.READ_PATH_REFUSED,
        TargetLockMonitorReason.OBSERVATION_REFUSED,
        TargetLockMonitorReason.UNSUPPORTED_PLATFORM,
        TargetLockMonitorReason.IDENTITY_ERROR,
        TargetLockMonitorReason.FOREGROUND_ERROR,
        TargetLockMonitorReason.READ_PATH_ERROR,
        TargetLockMonitorReason.OBSERVATION_ERROR,
        TargetLockMonitorReason.CLOCK_ERROR,
        TargetLockMonitorReason.PROCESS_EXIT,
        TargetLockMonitorReason.WORKER_ERROR,
        TargetLockMonitorReason.DELIVERY_ERROR,
        TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT,
    }
)


class _WorkerThread(Protocol):
    def start(self) -> None: ...


class _WorkerThreadFactory(Protocol):
    def __call__(self, target: Callable[[], None]) -> _WorkerThread: ...


class _LoadedProfileSessionFactory(Protocol):
    def __call__(self, profile: BuildProfile) -> BuildValidationSession: ...


class _IdentityChecker(Protocol):
    def __call__(self, session: BuildValidationSession) -> _IdentityCheckResult: ...


class _ForegroundChecker(Protocol):
    def __call__(self, session: BuildValidationSession) -> _ForegroundCheckResult: ...


class _ReadPathVerifier(Protocol):
    def __call__(self, session: BuildValidationSession) -> ReadPathVerificationResult: ...


class _TargetObserver(Protocol):
    def __call__(
        self,
        session: BuildValidationSession,
        verification: ReadPathVerificationResult,
    ) -> TargetLockObservationResult: ...


class _ControlDispatcher(Protocol):
    """Queue one callback without waiting for it to execute."""

    def __call__(self, delivery: Callable[[], None]) -> bool: ...


class _IdentityCheckerFactory(Protocol):
    def __call__(self) -> _IdentityChecker: ...


class _ForegroundCheckerFactory(Protocol):
    def __call__(self) -> _ForegroundChecker: ...


class _ReadPathVerifierFactory(Protocol):
    def __call__(self) -> _ReadPathVerifier: ...


class _TargetObserverFactory(Protocol):
    def __call__(self) -> _TargetObserver: ...


class TargetLockSessionWorker:
    """Own one injected session and serialize startup, transactions, and close."""

    def __init__(
        self,
        *,
        profile: BuildProfile,
        thread_factory: _WorkerThreadFactory,
        session_factory: _LoadedProfileSessionFactory,
        identity_factory: _IdentityCheckerFactory,
        foreground_factory: _ForegroundCheckerFactory,
        read_path_factory: _ReadPathVerifierFactory,
        observation_factory: _TargetObserverFactory,
        completion_clock: Callable[[], int],
        control_dispatcher: _ControlDispatcher,
    ) -> None:
        if type(profile) is not BuildProfile:
            raise TypeError("profile must be an exact BuildProfile")
        self._profile = profile
        self._thread_factory = thread_factory
        self._session_factory = session_factory
        self._identity_factory = identity_factory
        self._foreground_factory = foreground_factory
        self._read_path_factory = read_path_factory
        self._observation_factory = observation_factory
        self._completion_clock = completion_clock
        self._control_dispatcher = control_dispatcher
        self._control_thread = current_thread()
        self._condition = Condition(Lock())
        self._state = _WorkerLifecycle.CREATED
        self._thread: _WorkerThread | None = None
        self._worker_thread: Thread | None = None
        self._startup_request: _StartupRequest | None = None
        self._startup_callback: Callable[[object], None] | None = None
        self._cleanup_request: _CleanupRequest | None = None
        self._cleanup_callback: Callable[[object], None] | None = None
        self._pending_transaction: tuple[
            _TransactionRequest, Callable[[object], None]
        ] | None = None
        self._running = False
        self._stop_requested = False
        self._startup_attempted = False
        self._cleanup_delivery_attempted = False
        self._cleanup_failed = False
        self._last_transaction_generation = -1
        self._session: BuildValidationSession | None = None
        self._identity: _IdentityChecker | None = None
        self._foreground: _ForegroundChecker | None = None
        self._read_path: _ReadPathVerifier | None = None
        self._observation: _TargetObserver | None = None

    def start(
        self,
        request: _StartupRequest,
        callback: Callable[[object], None],
    ) -> bool:
        if type(request) is not _StartupRequest or not callable(callback):
            return False
        with self._condition:
            if self._state is not _WorkerLifecycle.CREATED or self._startup_attempted:
                return False
            self._startup_attempted = True
            self._startup_request = request
            self._startup_callback = callback
            self._state = _WorkerLifecycle.STARTING
        try:
            thread = self._thread_factory(self._run)
        except Exception:
            with self._condition:
                self._state = _WorkerLifecycle.STOPPED
            return False
        if not isinstance(thread, Thread) or thread.daemon:
            with self._condition:
                self._state = _WorkerLifecycle.STOPPED
            return False
        with self._condition:
            self._thread = thread
            self._worker_thread = thread
        try:
            thread.start()
        except Exception:
            with self._condition:
                self._thread = None
                self._worker_thread = None
                self._state = _WorkerLifecycle.STOPPED
            return False
        return True

    def submit(
        self,
        request: _TransactionRequest,
        callback: Callable[[object], None],
    ) -> bool:
        if type(request) is not _TransactionRequest or not callable(callback):
            return False
        with self._condition:
            startup = self._startup_request
            if (
                self._state is not _WorkerLifecycle.READY
                or self._stop_requested
                or self._pending_transaction is not None
                or self._running
                or startup is None
                or request.monitor_generation != startup.monitor_generation
                or request.session_generation != startup.session_generation
                or request.transaction_generation <= self._last_transaction_generation
            ):
                return False
            self._last_transaction_generation = request.transaction_generation
            self._pending_transaction = (request, callback)
            self._condition.notify()
            return True

    def stop(
        self,
        request: _CleanupRequest,
        callback: Callable[[object], None],
    ) -> bool:
        if type(request) is not _CleanupRequest or not callable(callback):
            return False
        with self._condition:
            if self._state is _WorkerLifecycle.STOPPED:
                return False
            if self._cleanup_request is not None:
                return False
            self._cleanup_request = request
            self._cleanup_callback = callback
            self._stop_requested = True
            self._pending_transaction = None
            self._state = _WorkerLifecycle.STOPPING
            self._condition.notify()
            return True

    def _run(self) -> None:
        self._require_worker_thread()
        startup_reason = self._perform_startup()
        request = self._startup_request
        callback = self._startup_callback

        with self._condition:
            stopped_during_startup = self._stop_requested
            accepted = startup_reason is TargetLockMonitorReason.WAITING
            if accepted and not stopped_during_startup:
                self._state = _WorkerLifecycle.READY

        if not stopped_during_startup and request is not None and callback is not None:
            result = _StartupResult(
                request.monitor_generation,
                request.session_generation,
                startup_reason,
            )
            if not self._dispatch(callback, result):
                with self._condition:
                    self._stop_requested = True
                    self._state = _WorkerLifecycle.STOPPING

        if accepted:
            self._run_ready_loop()
        else:
            with self._condition:
                while not self._stop_requested:
                    self._condition.wait()
        self._cleanup_on_worker()

    def _perform_startup(self) -> TargetLockMonitorReason:
        self._require_worker_thread()
        with self._condition:
            if self._stop_requested:
                return TargetLockMonitorReason.WAITING
        try:
            identity = self._identity_factory()
            foreground = self._foreground_factory()
            read_path = self._read_path_factory()
            observation = self._observation_factory()
        except Exception:
            return TargetLockMonitorReason.WORKER_CREATION_FAILED
        if not all(callable(value) for value in (identity, foreground, read_path, observation)):
            return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
        with self._condition:
            if self._stop_requested:
                return TargetLockMonitorReason.WAITING
        try:
            session = self._session_factory(self._profile)
        except Exception:
            return TargetLockMonitorReason.VALIDATION_ERROR
        if type(session) is not BuildValidationSession:
            return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT

        reason = _startup_reason(self._profile, session)
        if reason is not TargetLockMonitorReason.WAITING:
            cleanup_ok = self._close_session(session)
            return reason if cleanup_ok else TargetLockMonitorReason.CLEANUP_ERROR

        with self._condition:
            stopped = self._stop_requested
            if not stopped:
                self._session = session
                self._identity = identity
                self._foreground = foreground
                self._read_path = read_path
                self._observation = observation
        if stopped:
            cleanup_ok = self._close_session(session)
            return (
                TargetLockMonitorReason.WAITING
                if cleanup_ok
                else TargetLockMonitorReason.CLEANUP_ERROR
            )
        return TargetLockMonitorReason.WAITING

    def _run_ready_loop(self) -> None:
        while True:
            with self._condition:
                while self._pending_transaction is None and not self._stop_requested:
                    self._condition.wait()
                if self._stop_requested:
                    return
                pending = self._pending_transaction
                self._pending_transaction = None
                self._running = True
                self._state = _WorkerLifecycle.BUSY
            if pending is None:
                continue
            request, callback = pending
            result = self._perform_transaction(request)
            with self._condition:
                self._running = False
                stopped = self._stop_requested
                self._state = (
                    _WorkerLifecycle.STOPPING if stopped else _WorkerLifecycle.READY
                )
            if stopped:
                return
            if not self._dispatch(callback, result):
                with self._condition:
                    self._stop_requested = True
                    self._state = _WorkerLifecycle.STOPPING
                return

    def _perform_transaction(self, request: _TransactionRequest) -> _TransactionResult:
        self._require_worker_thread()
        startup = self._startup_request
        if (
            type(request) is not _TransactionRequest
            or startup is None
            or request.monitor_generation != startup.monitor_generation
            or request.session_generation != startup.session_generation
        ):
            return self._finish_transaction(
                request, TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT, None
            )
        session = self._session
        identity = self._identity
        foreground = self._foreground
        read_path = self._read_path
        observation = self._observation
        if (
            session is None
            or identity is None
            or foreground is None
            or read_path is None
            or observation is None
        ):
            return self._finish_transaction(
                request, TargetLockMonitorReason.WORKER_ERROR, None
            )

        reason = self._identity_reason(identity, session)
        if reason is not None:
            return self._finish_transaction(request, reason, None)
        reason = self._foreground_reason(foreground, session)
        if reason is not None:
            return self._finish_transaction(request, reason, None)

        try:
            verification = read_path(session)
        except Exception:
            return self._finish_transaction(
                request, TargetLockMonitorReason.READ_PATH_ERROR, None
            )
        reason = _read_path_reason(verification)
        if reason is not None:
            return self._finish_transaction(request, reason, None)

        try:
            observed = observation(session, verification)
        except Exception:
            return self._finish_transaction(
                request, TargetLockMonitorReason.OBSERVATION_ERROR, None
            )
        reason, fact_state = _observation_reason(observed)
        if reason not in _FACT_REASONS:
            return self._finish_transaction(request, reason, None)

        post_reason = self._foreground_reason(foreground, session)
        if post_reason is not None:
            return self._finish_transaction(request, post_reason, None)
        post_reason = self._identity_reason(identity, session)
        if post_reason is not None:
            return self._finish_transaction(request, post_reason, None)
        post_reason = self._foreground_reason(foreground, session)
        if post_reason is not None:
            return self._finish_transaction(request, post_reason, None)
        return self._finish_transaction(request, reason, fact_state)

    @staticmethod
    def _identity_reason(
        operation: _IdentityChecker,
        session: BuildValidationSession,
    ) -> TargetLockMonitorReason | None:
        try:
            result = operation(session)
        except Exception:
            return TargetLockMonitorReason.IDENTITY_ERROR
        if type(result) is not _IdentityCheckResult:
            return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
        return {
            _IdentityCheckOutcome.STABLE: None,
            _IdentityCheckOutcome.CHANGED: TargetLockMonitorReason.IDENTITY_CHANGED,
            _IdentityCheckOutcome.PROCESS_EXIT: TargetLockMonitorReason.PROCESS_EXIT,
            _IdentityCheckOutcome.REFUSED: TargetLockMonitorReason.IDENTITY_REFUSED,
            _IdentityCheckOutcome.UNSUPPORTED: TargetLockMonitorReason.UNSUPPORTED_PLATFORM,
            _IdentityCheckOutcome.ERROR: TargetLockMonitorReason.IDENTITY_ERROR,
        }[result.outcome]

    @staticmethod
    def _foreground_reason(
        operation: _ForegroundChecker,
        session: BuildValidationSession,
    ) -> TargetLockMonitorReason | None:
        try:
            result = operation(session)
        except Exception:
            return TargetLockMonitorReason.FOREGROUND_ERROR
        if type(result) is not _ForegroundCheckResult:
            return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
        return {
            _ForegroundCheckOutcome.MATCHED: None,
            _ForegroundCheckOutcome.MISMATCH: TargetLockMonitorReason.FOREGROUND_MISMATCH,
            _ForegroundCheckOutcome.UNAVAILABLE: TargetLockMonitorReason.FOREGROUND_UNAVAILABLE,
            _ForegroundCheckOutcome.UNSUPPORTED: TargetLockMonitorReason.UNSUPPORTED_PLATFORM,
            _ForegroundCheckOutcome.ERROR: TargetLockMonitorReason.FOREGROUND_ERROR,
        }[result.outcome]

    def _finish_transaction(
        self,
        request: _TransactionRequest,
        reason: TargetLockMonitorReason,
        fact_state: TargetLockFactState | None,
    ) -> _TransactionResult:
        try:
            completed_at_ns = self._completion_clock()
            _bounded_integer("completed_at_ns", completed_at_ns)
        except Exception:
            completed_at_ns = request.started_at_ns
            reason = TargetLockMonitorReason.CLOCK_ERROR
            fact_state = None
        return _TransactionResult(
            request.monitor_generation,
            request.session_generation,
            request.transaction_generation,
            completed_at_ns,
            reason,
            fact_state,
        )

    def _cleanup_on_worker(self) -> None:
        self._require_worker_thread()
        session = self._session
        self._session = None
        close_succeeded = True if session is None else self._close_session(session)
        success = close_succeeded and not self._cleanup_failed
        with self._condition:
            self._state = _WorkerLifecycle.STOPPED
            request = self._cleanup_request
            callback = self._cleanup_callback
            if self._cleanup_delivery_attempted:
                return
            self._cleanup_delivery_attempted = True
        if request is None or callback is None:
            return
        result = _CleanupResult(
            request.monitor_generation,
            request.session_generation,
            _CleanupOutcome.COMPLETED if success else _CleanupOutcome.ERROR,
        )
        self._dispatch(callback, result)

    def _close_session(self, session: BuildValidationSession) -> bool:
        self._require_worker_thread()
        try:
            session.close()
        except Exception:
            self._cleanup_failed = True
            return False
        return True

    def _dispatch(self, callback: Callable[[object], None], result: object) -> bool:
        delivery_failed = False

        def deliver() -> None:
            nonlocal delivery_failed
            try:
                if current_thread() is not self._control_thread:
                    raise RuntimeError("control delivery executed on the wrong context")
                callback(result)
            except Exception:
                delivery_failed = True
                with self._condition:
                    if self._state is not _WorkerLifecycle.STOPPED:
                        self._stop_requested = True
                        self._pending_transaction = None
                        self._state = _WorkerLifecycle.STOPPING
                        self._condition.notify()

        try:
            accepted = self._control_dispatcher(deliver) is True
        except Exception:
            return False
        return accepted and not delivery_failed

    def _require_worker_thread(self) -> None:
        if self._worker_thread is None or current_thread() is not self._worker_thread:
            raise RuntimeError("worker-owned operation used outside the worker thread")


def _startup_reason(
    profile: BuildProfile,
    session: BuildValidationSession,
) -> TargetLockMonitorReason:
    result = session.result
    if (
        type(profile.label) is not str
        or not profile.label
        or type(profile.process_name) is not str
        or not profile.process_name
        or type(profile.module_name) is not str
        or not profile.module_name
        or type(profile.executable_sha256) is not str
        or type(result) is not BuildValidationResult
        or type(result.state) is not BuildValidationState
        or type(result.reason) is not ValidationReason
    ):
        return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
    if result.state is BuildValidationState.ERROR:
        return (
            TargetLockMonitorReason.VALIDATION_ERROR
            if result.reason is ValidationReason.UNEXPECTED_FAILURE
            else TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
        )
    refusal_reasons = {
        ValidationReason.PROFILE_MALFORMED,
        ValidationReason.UNSUPPORTED_OS,
        ValidationReason.PROCESS_MISSING,
        ValidationReason.PROCESS_AMBIGUOUS,
        ValidationReason.EXECUTABLE_MISSING,
        ValidationReason.IDENTITY_MISMATCH,
        ValidationReason.WRONG_SIZE,
        ValidationReason.WRONG_HASH,
        ValidationReason.ACCESS_FAILURE,
    }
    if result.state is BuildValidationState.REFUSED and result.reason in refusal_reasons:
        if result.reason is ValidationReason.UNSUPPORTED_OS:
            return TargetLockMonitorReason.UNSUPPORTED_PLATFORM
        if result.reason is ValidationReason.PROCESS_MISSING:
            return TargetLockMonitorReason.PROCESS_EXIT
        return TargetLockMonitorReason.VALIDATION_REFUSED
    if (
        result.state is not BuildValidationState.VALIDATED
        or result.reason is not ValidationReason.EXACT_MATCH
    ):
        return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
    identity = result.identity
    process = session.process
    coherent = (
        result.accepted
        and type(process) is OwnedReadOnlyProcess
        and not process.closed
        and type(identity) is ExecutableIdentity
        and type(identity.process_id) is int
        and identity.process_id > 0
        and type(identity.module_base) is int
        and 0 < identity.module_base <= (1 << 64) - 1
        and type(identity.process_name) is str
        and type(identity.module_name) is str
        and identity.process_name.casefold() == profile.process_name.casefold()
        and identity.module_name.casefold() == profile.module_name.casefold()
        and result.build_label == profile.label
        and result.executable_sha256 == profile.executable_sha256
    )
    return (
        TargetLockMonitorReason.WAITING
        if coherent
        else TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
    )


def _read_path_reason(result: object) -> TargetLockMonitorReason | None:
    if type(result) is not ReadPathVerificationResult or type(result.state) is not ReadPathVerificationState:
        return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT
    return {
        ReadPathVerificationState.VERIFIED: None,
        ReadPathVerificationState.REFUSED: TargetLockMonitorReason.READ_PATH_REFUSED,
        ReadPathVerificationState.ERROR: TargetLockMonitorReason.READ_PATH_ERROR,
        ReadPathVerificationState.NOT_REQUESTED: TargetLockMonitorReason.READ_PATH_REFUSED,
    }[result.state]


def _observation_reason(
    result: object,
) -> tuple[TargetLockMonitorReason, TargetLockFactState | None]:
    if (
        type(result) is not TargetLockObservationResult
        or type(result.status) is not TargetLockObservationState
        or type(result.reason_code) is not TargetLockObservationReason
    ):
        return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT, None
    if result.status is TargetLockObservationState.OBSERVED:
        if result.target_present is True:
            return TargetLockMonitorReason.TARGET_PRESENT, TargetLockFactState.PRESENT
        if result.target_present is False:
            return TargetLockMonitorReason.TARGET_ABSENT, TargetLockFactState.ABSENT
        return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT, None
    if result.target_present is not None:
        return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT, None
    if result.status is TargetLockObservationState.UNAVAILABLE:
        reason = (
            TargetLockMonitorReason.EVIDENCE_CHANGED
            if result.reason_code
            in {
                TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED,
                TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
            }
            else TargetLockMonitorReason.OBSERVATION_UNAVAILABLE
        )
        return reason, None
    if result.status is TargetLockObservationState.REFUSED:
        return TargetLockMonitorReason.OBSERVATION_REFUSED, None
    if result.status is TargetLockObservationState.ERROR:
        return TargetLockMonitorReason.OBSERVATION_ERROR, None
    return TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT, None
