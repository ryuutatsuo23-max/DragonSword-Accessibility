"""Serialized target-lock monitor coordinator for Automation B1.

P4 makes startup, retained-session ownership, bounded transactions, and physical
cleanup worker responsibilities. This coordinator retains only logical policy,
scheduling, generation, fact-authority, and categorical delivery ownership.
P6 supplies one immutable approved policy; B2 selects it only through the
explicit recurring target-lock monitor mode.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from threading import RLock, current_thread
from typing import Protocol

from dragonsword_accessibility.models import (
    TargetLockFact,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
)
from dragonsword_accessibility.services.target_lock_session_worker import (
    _CleanupOutcome,
    _CleanupRequest,
    _CleanupResult,
    _StartupRequest,
    _StartupResult,
    _TransactionRequest,
    _TransactionResult,
)


_MAX_SAFE_INTEGER = (1 << 63) - 1


def _positive_integer(name: str, value: object) -> int:
    if type(value) is not int or value <= 0 or value > _MAX_SAFE_INTEGER:
        raise ValueError(f"{name} must be a positive bounded integer")
    return value


def _generation(name: str, value: object) -> int:
    if type(value) is not int or value < 0 or value > _MAX_SAFE_INTEGER:
        raise ValueError(f"{name} must be a non-negative bounded integer")
    return value


def _checked_deadline(start_ns: object, delay_ns: object) -> int:
    start = _generation("deadline start", start_ns)
    delay = _positive_integer("deadline delay", delay_ns)
    if start > _MAX_SAFE_INTEGER - delay:
        raise ValueError("derived deadline is outside the bounded integer range")
    return start + delay


def _checked_increment(value: object) -> int:
    number = _generation("generation", value)
    if number == _MAX_SAFE_INTEGER:
        raise ValueError("generation cannot be incremented safely")
    return number + 1


@dataclass(frozen=True)
class _TargetLockMonitorPolicy:
    initial_delay_ns: int
    observation_interval_ns: int
    maximum_fact_age_ns: int
    maximum_transaction_duration_ns: int
    maximum_scheduler_lateness_ns: int
    maximum_tick_count: int

    def __post_init__(self) -> None:
        for name in (
            "initial_delay_ns",
            "observation_interval_ns",
            "maximum_fact_age_ns",
            "maximum_transaction_duration_ns",
            "maximum_scheduler_lateness_ns",
            "maximum_tick_count",
        ):
            _positive_integer(name, getattr(self, name))


APPROVED_TARGET_LOCK_MONITOR_POLICY = _TargetLockMonitorPolicy(
    initial_delay_ns=100_000_000,
    observation_interval_ns=100_000_000,
    maximum_fact_age_ns=250_000_000,
    maximum_transaction_duration_ns=250_000_000,
    maximum_scheduler_lateness_ns=100_000_000,
    maximum_tick_count=216_000,
)


@dataclass(frozen=True)
class _ScheduledTickToken:
    monitor_generation: int
    session_generation: int
    schedule_generation: int
    due_at_ns: int


class MonotonicClock(Protocol):
    def __call__(self) -> int: ...


class OneShotScheduler(Protocol):
    """Injected non-blocking scheduler; callbacks must not run inline."""

    def schedule(
        self,
        delay_ns: int,
        token: _ScheduledTickToken,
        callback: Callable[[object], None],
    ) -> bool: ...

    def cancel(self, token: _ScheduledTickToken) -> None: ...


class SerializedWorker(Protocol):
    """Injected worker; startup and transaction callbacks must not run inline."""

    def start(self, request: _StartupRequest, callback: Callable[[object], None]) -> bool: ...

    def submit(self, request: _TransactionRequest, callback: Callable[[object], None]) -> bool: ...

    def stop(self, request: _CleanupRequest, callback: Callable[[object], None]) -> bool: ...


class SerializedWorkerFactory(Protocol):
    def __call__(self) -> SerializedWorker: ...


class StatusFactSink(Protocol):
    """Synchronous, non-blocking sanitized publication boundary."""

    def __call__(self, status: TargetLockMonitorStatus, fact: TargetLockFact | None) -> None: ...


_TRANSIENT_REASONS = frozenset(
    {
        TargetLockMonitorReason.EVIDENCE_CHANGED,
        TargetLockMonitorReason.OBSERVATION_UNAVAILABLE,
        TargetLockMonitorReason.FOREGROUND_MISMATCH,
        TargetLockMonitorReason.FOREGROUND_UNAVAILABLE,
        TargetLockMonitorReason.TICK_LATE,
        TargetLockMonitorReason.TRANSACTION_EXPIRED,
    }
)
_FACT_REASONS = {
    TargetLockMonitorReason.TARGET_PRESENT: TargetLockFactState.PRESENT,
    TargetLockMonitorReason.TARGET_ABSENT: TargetLockFactState.ABSENT,
}
_PUBLIC_STOP_REASONS = frozenset(
    {
        TargetLockMonitorReason.USER_STOP,
        TargetLockMonitorReason.EMERGENCY_STOP,
        TargetLockMonitorReason.QUIT,
        TargetLockMonitorReason.PROCESS_EXIT,
        TargetLockMonitorReason.WINDOW_CLOSE,
        TargetLockMonitorReason.SHUTDOWN,
        TargetLockMonitorReason.GENERATION_REPLACED,
    }
)


class TargetLockMonitorCoordinator:
    """Own one logical monitor generation around one injected session worker."""

    def __init__(
        self,
        *,
        policy: _TargetLockMonitorPolicy,
        clock: MonotonicClock,
        scheduler: OneShotScheduler,
        worker_factory: SerializedWorkerFactory,
        sink: StatusFactSink,
        retain_status_history: bool = True,
    ) -> None:
        if type(retain_status_history) is not bool:
            raise TypeError("retain_status_history must be a bool")
        self._policy = policy
        self._clock = clock
        self._scheduler = scheduler
        self._worker_factory = worker_factory
        self._sink = sink
        self._retain_status_history = retain_status_history
        self._lock = RLock()
        self._control_thread = current_thread()
        self._state = TargetLockMonitorState.NOT_REQUESTED
        self._reason = TargetLockMonitorReason.NOT_REQUESTED
        self._status = TargetLockMonitorStatus(self._state, self._reason, None, False)
        self._status_history = [self._status]
        self._eligible = False
        self._monitor_generation = 0
        self._session_generation = 0
        self._schedule_generation = 0
        self._transaction_generation = 0
        self._tick_count = 0
        self._last_clock_ns: int | None = None
        self._scheduled_token: _ScheduledTickToken | None = None
        self._startup_request: _StartupRequest | None = None
        self._active_request: _TransactionRequest | None = None
        self._cleanup_request: _CleanupRequest | None = None
        self._fact: TargetLockFact | None = None
        self._worker: SerializedWorker | None = None
        self._cleanup_requested = False
        self._stop_reason: TargetLockMonitorReason | None = None
        self._schedule_call_active = False
        self._synchronous_schedule_delivery = False
        self._startup_call_active = False
        self._synchronous_startup_delivery = False
        self._submit_call_active = False
        self._synchronous_result_delivery = False

    @property
    def status(self) -> TargetLockMonitorStatus:
        with self._lock:
            return self._status

    @property
    def status_history(self) -> tuple[TargetLockMonitorStatus, ...]:
        with self._lock:
            return tuple(self._status_history)

    def _record_status(self, status: TargetLockMonitorStatus) -> None:
        if self._retain_status_history:
            self._status_history.append(status)
        else:
            self._status_history[:] = (status,)

    def start(self, *, session_generation: int) -> bool:
        with self._lock:
            if type(self) is not TargetLockMonitorCoordinator:
                return False
            if self._state is not TargetLockMonitorState.NOT_REQUESTED:
                return False
            self._publish_status(
                TargetLockMonitorState.VALIDATING,
                TargetLockMonitorReason.VALIDATING,
                None,
                False,
            )
            if self._state is not TargetLockMonitorState.VALIDATING:
                return False
            if type(self._policy) is not _TargetLockMonitorPolicy:
                self._begin_stop(TargetLockMonitorReason.INVALID_POLICY)
                return False
            try:
                _generation("session_generation", session_generation)
                self._monitor_generation = _checked_increment(self._monitor_generation)
            except (TypeError, ValueError):
                self._begin_stop(TargetLockMonitorReason.INVALID_POLICY)
                return False
            self._session_generation = session_generation
            try:
                worker = self._worker_factory()
            except Exception:
                self._begin_stop(TargetLockMonitorReason.WORKER_CREATION_FAILED)
                return False
            if self._state is not TargetLockMonitorState.VALIDATING:
                return False
            self._worker = worker
            request = _StartupRequest(self._monitor_generation, self._session_generation)
            self._startup_request = request
            try:
                self._startup_call_active = True
                self._synchronous_startup_delivery = False
                accepted = worker.start(request, self._startup_delivered)
            except Exception:
                self._startup_call_active = False
                self._begin_stop(TargetLockMonitorReason.WORKER_CREATION_FAILED)
                return False
            self._startup_call_active = False
            if self._synchronous_startup_delivery:
                self._begin_stop(TargetLockMonitorReason.DELIVERY_ERROR)
                return False
            if accepted is not True:
                self._worker = None
                self._begin_stop(TargetLockMonitorReason.WORKER_CREATION_FAILED)
                return False
            return self._state is TargetLockMonitorState.VALIDATING

    def stop(self, reason: TargetLockMonitorReason) -> bool:
        with self._lock:
            if type(reason) is not TargetLockMonitorReason or reason not in _PUBLIC_STOP_REASONS:
                return False
            if self._state in {TargetLockMonitorState.STOPPING, TargetLockMonitorState.STOPPED}:
                return True
            self._begin_stop(reason)
            return True

    def current_fact(self) -> TargetLockFact | None:
        with self._lock:
            if self._state is not TargetLockMonitorState.WAITING or not self._eligible or self._fact is None:
                return None
            try:
                now_ns = self._clock_now()
            except Exception:
                self._begin_stop(TargetLockMonitorReason.CLOCK_ERROR)
                return None
            if self._state is not TargetLockMonitorState.WAITING or not self._eligible or self._fact is None:
                return None
            if now_ns < self._fact.observed_at_ns:
                self._begin_stop(TargetLockMonitorReason.CLOCK_ERROR)
                return None
            if now_ns - self._fact.observed_at_ns > self._policy.maximum_fact_age_ns:
                self._fact = None
                self._publish_status(TargetLockMonitorState.WAITING, TargetLockMonitorReason.FACT_EXPIRED, None, False)
                return None
            return self._fact

    def _startup_delivered(self, result: object) -> None:
        with self._lock:
            if self._startup_call_active:
                self._synchronous_startup_delivery = True
                return
            if current_thread() is not self._control_thread:
                if self._state is TargetLockMonitorState.VALIDATING:
                    self._begin_stop(TargetLockMonitorReason.DELIVERY_ERROR)
                return
            request = self._startup_request
            if self._state is not TargetLockMonitorState.VALIDATING or request is None:
                return
            if type(result) is not _StartupResult:
                self._begin_stop(TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT)
                return
            if (
                result.monitor_generation != request.monitor_generation
                or result.session_generation != request.session_generation
                or result.monitor_generation != self._monitor_generation
                or result.session_generation != self._session_generation
            ):
                return
            if not _valid_startup_result(result):
                self._begin_stop(TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT)
                return
            self._startup_request = None
            if result.reason is not TargetLockMonitorReason.WAITING:
                self._begin_stop(result.reason)
                return
            self._eligible = True
            self._publish_status(TargetLockMonitorState.WAITING, TargetLockMonitorReason.WAITING, None, False)
            if not self._eligible:
                return
            try:
                now_ns = self._clock_now()
            except Exception:
                self._begin_stop(TargetLockMonitorReason.CLOCK_ERROR)
                return
            self._schedule_tick(self._policy.initial_delay_ns, now_ns)

    def _clock_now(self) -> int:
        value = self._clock()
        _generation("monotonic clock", value)
        if self._last_clock_ns is not None and value < self._last_clock_ns:
            raise ValueError("monotonic clock moved backwards")
        self._last_clock_ns = value
        return value

    def _schedule_tick(self, delay_ns: int, base_ns: int) -> bool:
        if not self._eligible or self._scheduled_token is not None:
            self._begin_stop(TargetLockMonitorReason.SCHEDULER_ERROR)
            return False
        try:
            due_at_ns = _checked_deadline(base_ns, delay_ns)
            next_generation = _checked_increment(self._schedule_generation)
            token = _ScheduledTickToken(
                self._monitor_generation, self._session_generation, next_generation, due_at_ns
            )
            self._schedule_generation = next_generation
            self._scheduled_token = token
        except Exception:
            self._scheduled_token = None
            self._begin_stop(TargetLockMonitorReason.SCHEDULER_ERROR)
            return False
        return self._arm_scheduled_token(delay_ns, token)

    def _arm_scheduled_token(
        self,
        delay_ns: int,
        token: _ScheduledTickToken,
    ) -> bool:
        try:
            self._schedule_call_active = True
            self._synchronous_schedule_delivery = False
            accepted = self._scheduler.schedule(
                delay_ns, token, self._scheduled_tick_delivered
            )
        except Exception:
            self._schedule_call_active = False
            if self._scheduled_token == token:
                self._scheduled_token = None
            self._begin_stop(TargetLockMonitorReason.SCHEDULER_ERROR)
            return False
        self._schedule_call_active = False
        if self._synchronous_schedule_delivery:
            if self._scheduled_token == token:
                self._scheduled_token = None
            try:
                self._scheduler.cancel(token)
            except Exception:
                pass
            self._begin_stop(TargetLockMonitorReason.SCHEDULER_ERROR)
            return False
        if accepted is not True:
            if self._scheduled_token == token:
                self._scheduled_token = None
            self._begin_stop(TargetLockMonitorReason.SCHEDULER_ERROR)
            return False
        return True

    def _scheduled_tick_delivered(self, token: object) -> None:
        with self._lock:
            if self._schedule_call_active:
                self._synchronous_schedule_delivery = True
                return
            if (
                current_thread() is not self._control_thread
                or self._state is not TargetLockMonitorState.WAITING
                or not self._eligible
                or type(token) is not _ScheduledTickToken
                or not _valid_scheduled_tick_token(token)
                or self._scheduled_token is None
                or token != self._scheduled_token
                or token.monitor_generation != self._monitor_generation
                or token.session_generation != self._session_generation
            ):
                return
            try:
                now_ns = self._clock_now()
            except Exception:
                self._begin_stop(TargetLockMonitorReason.CLOCK_ERROR)
                return
            if now_ns < token.due_at_ns:
                self._arm_scheduled_token(token.due_at_ns - now_ns, token)
                return
            self._scheduled_token = None
            self._fact = None
            try:
                self._tick_count = _checked_increment(self._tick_count)
            except ValueError:
                self._begin_stop(TargetLockMonitorReason.INVALID_POLICY)
                return
            if now_ns - token.due_at_ns > self._policy.maximum_scheduler_lateness_ns:
                self._complete_cycle(TargetLockMonitorReason.TICK_LATE, None, now_ns)
                return
            try:
                transaction_generation = _checked_increment(self._transaction_generation)
            except ValueError:
                self._begin_stop(TargetLockMonitorReason.INVALID_POLICY)
                return
            self._transaction_generation = transaction_generation
            request = _TransactionRequest(
                self._monitor_generation, self._session_generation, transaction_generation, now_ns
            )
            self._active_request = request
            self._publish_status(TargetLockMonitorState.READING, TargetLockMonitorReason.READING, None, False)
            if not self._eligible or self._worker is None:
                return
            try:
                self._submit_call_active = True
                self._synchronous_result_delivery = False
                submitted = self._worker.submit(request, self._transaction_delivered)
            except Exception:
                self._submit_call_active = False
                self._begin_stop(TargetLockMonitorReason.WORKER_ERROR)
                return
            self._submit_call_active = False
            if self._synchronous_result_delivery:
                self._begin_stop(TargetLockMonitorReason.DELIVERY_ERROR)
                return
            if submitted is not True:
                self._begin_stop(TargetLockMonitorReason.WORKER_ERROR)

    def _transaction_delivered(self, result: object) -> None:
        with self._lock:
            if self._submit_call_active:
                self._synchronous_result_delivery = True
                return
            if current_thread() is not self._control_thread:
                if self._state is TargetLockMonitorState.READING:
                    self._begin_stop(TargetLockMonitorReason.DELIVERY_ERROR)
                return
            if self._state is not TargetLockMonitorState.READING or not self._eligible or self._active_request is None:
                return
            if type(result) is not _TransactionResult:
                self._begin_stop(TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT)
                return
            request = self._active_request
            if (
                result.monitor_generation != request.monitor_generation
                or result.session_generation != request.session_generation
                or result.transaction_generation != request.transaction_generation
                or result.monitor_generation != self._monitor_generation
                or result.session_generation != self._session_generation
            ):
                return
            if not _valid_transaction_result(result):
                self._begin_stop(TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT)
                return
            self._active_request = None
            if result.completed_at_ns < request.started_at_ns:
                self._begin_stop(TargetLockMonitorReason.CLOCK_ERROR)
                return
            if result.completed_at_ns - request.started_at_ns > self._policy.maximum_transaction_duration_ns:
                self._complete_cycle(TargetLockMonitorReason.TRANSACTION_EXPIRED, None, result.completed_at_ns)
                return
            self._last_clock_ns = max(
                result.completed_at_ns,
                self._last_clock_ns if self._last_clock_ns is not None else 0,
            )
            if result.reason in _FACT_REASONS:
                fact = TargetLockFact(
                    result.fact_state,
                    result.completed_at_ns,
                    result.session_generation,
                    result.monitor_generation,
                    result.transaction_generation,
                    request.started_at_ns,
                )
                self._complete_cycle(result.reason, fact, result.completed_at_ns)
                return
            if result.reason in _TRANSIENT_REASONS:
                self._complete_cycle(result.reason, None, result.completed_at_ns)
                return
            self._begin_stop(result.reason)

    def _complete_cycle(
        self,
        reason: TargetLockMonitorReason,
        fact: TargetLockFact | None,
        completed_at_ns: int,
    ) -> None:
        if not self._eligible:
            return
        self._fact = fact
        self._publish_status(TargetLockMonitorState.WAITING, reason, fact, False)
        if not self._eligible:
            return
        if self._tick_count >= self._policy.maximum_tick_count:
            self._begin_stop(TargetLockMonitorReason.SESSION_LIMIT_REACHED)
            return
        self._schedule_tick(self._policy.observation_interval_ns, completed_at_ns)

    def _publish_status(
        self,
        state: TargetLockMonitorState,
        reason: TargetLockMonitorReason,
        fact: TargetLockFact | None,
        cleanup_pending: bool,
    ) -> bool:
        self._state = state
        self._reason = reason
        status = TargetLockMonitorStatus(
            state, reason, fact.state if fact is not None else None, cleanup_pending
        )
        self._status = status
        self._record_status(status)
        try:
            self._sink(status, fact)
        except Exception:
            if state not in {TargetLockMonitorState.STOPPING, TargetLockMonitorState.STOPPED}:
                self._begin_stop(TargetLockMonitorReason.DELIVERY_ERROR, publish_stopping=False)
            else:
                self._reason = TargetLockMonitorReason.DELIVERY_ERROR
                self._status = TargetLockMonitorStatus(
                    state, TargetLockMonitorReason.DELIVERY_ERROR, None, cleanup_pending
                )
                self._record_status(self._status)
                if state is TargetLockMonitorState.STOPPING:
                    self._stop_reason = TargetLockMonitorReason.DELIVERY_ERROR
            return False
        return True

    def _begin_stop(
        self,
        reason: TargetLockMonitorReason,
        *,
        publish_stopping: bool = True,
    ) -> None:
        if self._state in {TargetLockMonitorState.STOPPING, TargetLockMonitorState.STOPPED}:
            return
        self._eligible = False
        self._fact = None
        self._startup_request = None
        self._active_request = None
        self._stop_reason = reason
        try:
            self._monitor_generation = _checked_increment(self._monitor_generation)
            self._session_generation = _checked_increment(self._session_generation)
        except ValueError:
            self._stop_reason = TargetLockMonitorReason.INVALID_POLICY
        token = self._scheduled_token
        self._scheduled_token = None
        if token is not None:
            try:
                self._scheduler.cancel(token)
            except Exception:
                self._stop_reason = TargetLockMonitorReason.SCHEDULER_ERROR

        cleanup_pending = self._worker is not None
        if publish_stopping:
            self._publish_status(
                TargetLockMonitorState.STOPPING, self._stop_reason, None, cleanup_pending
            )
        else:
            self._state = TargetLockMonitorState.STOPPING
            self._reason = self._stop_reason
            self._status = TargetLockMonitorStatus(self._state, self._reason, None, cleanup_pending)
            self._record_status(self._status)
        if not cleanup_pending:
            self._finish_cleanup(True)
            return
        if self._cleanup_requested:
            return
        self._cleanup_requested = True
        request = _CleanupRequest(self._monitor_generation, self._session_generation)
        self._cleanup_request = request
        try:
            accepted = self._worker.stop(request, self._cleanup_completed)
        except Exception:
            self._finish_cleanup(False)
            return
        if accepted is not True:
            self._finish_cleanup(False)

    def _cleanup_completed(self, result: object) -> None:
        with self._lock:
            if current_thread() is not self._control_thread:
                if self._state is TargetLockMonitorState.STOPPING:
                    self._finish_cleanup(False)
                return
            request = self._cleanup_request
            if self._state is not TargetLockMonitorState.STOPPING or request is None:
                return
            if type(result) is not _CleanupResult:
                self._finish_cleanup(False)
                return
            if result.monitor_generation != request.monitor_generation or result.session_generation != request.session_generation:
                return
            if not _valid_cleanup_result(result):
                self._finish_cleanup(False)
                return
            self._cleanup_request = None
            self._finish_cleanup(result.outcome is _CleanupOutcome.COMPLETED)

    def _finish_cleanup(self, success: bool) -> None:
        if self._state is TargetLockMonitorState.STOPPED:
            return
        reason = (
            self._stop_reason
            if success and self._stop_reason is not None
            else TargetLockMonitorReason.CLEANUP_ERROR
        )
        self._publish_status(TargetLockMonitorState.STOPPED, reason, None, False)


def _valid_scheduled_tick_token(token: _ScheduledTickToken) -> bool:
    return all(
        type(value) is int and 0 <= value <= _MAX_SAFE_INTEGER
        for value in (
            token.monitor_generation,
            token.session_generation,
            token.schedule_generation,
            token.due_at_ns,
        )
    )


def _valid_startup_result(result: _StartupResult) -> bool:
    return (
        type(result.monitor_generation) is int
        and 0 <= result.monitor_generation <= _MAX_SAFE_INTEGER
        and type(result.session_generation) is int
        and 0 <= result.session_generation <= _MAX_SAFE_INTEGER
        and type(result.reason) is TargetLockMonitorReason
        and result.reason
        in {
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


def _valid_transaction_result(result: _TransactionResult) -> bool:
    if any(
        type(value) is not int or value < 0 or value > _MAX_SAFE_INTEGER
        for value in (
            result.monitor_generation,
            result.session_generation,
            result.transaction_generation,
            result.completed_at_ns,
        )
    ) or type(result.reason) is not TargetLockMonitorReason:
        return False
    expected = _FACT_REASONS.get(result.reason)
    if expected is not None:
        return result.fact_state is expected
    return result.fact_state is None and (
        result.reason in _TRANSIENT_REASONS
        or result.reason
        in {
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


def _valid_cleanup_result(result: _CleanupResult) -> bool:
    return (
        type(result.monitor_generation) is int
        and 0 <= result.monitor_generation <= _MAX_SAFE_INTEGER
        and type(result.session_generation) is int
        and 0 <= result.session_generation <= _MAX_SAFE_INTEGER
        and type(result.outcome) is _CleanupOutcome
    )
