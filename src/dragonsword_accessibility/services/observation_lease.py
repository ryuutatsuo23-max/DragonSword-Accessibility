"""Synthetic injected observation-lease coordination for prerequisite P2.

The backend is injected, non-blocking, and remains the physical-resource owner.
This module creates no thread, timer, scheduler, process access, or native API.
All current-attempt mutation and callback delivery is bound to the control
thread that begins the single acquisition attempt.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from threading import RLock, get_ident
from typing import Protocol

from dragonsword_accessibility.models import (
    ObservationLeaseReason,
    ObservationLeaseState,
    ObservationLeaseStatus,
)


_MAX_GENERATION = (1 << 63) - 1
_NO_DELIVERY = object()
_TERMINAL_STATES = frozenset(
    {
        ObservationLeaseState.STOPPED,
        ObservationLeaseState.REFUSED,
        ObservationLeaseState.ERROR,
    }
)


class _AcquisitionOutcome(str, Enum):
    ACQUIRED = "ACQUIRED"
    BUSY = "BUSY"
    ABANDONED = "ABANDONED"
    REFUSED = "REFUSED"
    ERROR = "ERROR"


class _ReleaseOutcome(str, Enum):
    RELEASED = "RELEASED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class _AcquisitionResult:
    generation: int
    outcome: _AcquisitionOutcome


@dataclass(frozen=True)
class _ReleaseResult:
    generation: int
    outcome: _ReleaseOutcome


class _ObservationLeaseBackend(Protocol):
    """Injected non-blocking backend that always owns physical cleanup.

    A callback return of ``True`` acknowledges only one structurally valid
    delivery in the current control context. A callback return of ``False``
    leaves any physical cleanup with the backend.

    For acquisition, ownership is not accepted unless ``request_acquire``
    itself subsequently returns literal ``True``. If that call returns
    ``False``, returns a non-Boolean value, or raises after an inline acquired
    callback, the backend must clean any physical acquisition and must not
    expect a coordinator release request.
    """

    def request_acquire(
        self,
        generation: int,
        callback: Callable[[object], bool],
    ) -> bool:
        """Begin one request; retain cleanup unless literal ``True`` returns."""

        ...

    def request_release(
        self,
        generation: int,
        callback: Callable[[object], bool],
    ) -> bool:
        """Begin cleanup; retain responsibility for any unaccepted delivery."""

        ...


class _StatusSink(Protocol):
    def __call__(self, status: ObservationLeaseStatus) -> None: ...


def _valid_generation(value: object) -> bool:
    return type(value) is int and 1 <= value <= _MAX_GENERATION


class ObservationLeaseCoordinator:
    """Coordinate one injected observation-lease acquisition and cleanup.

    ``request_acquire`` returns ``True`` only when the backend accepted the one
    non-blocking request with literal ``True``. ``claim_protected_owner`` returns
    the private cleanup token on its single valid success, otherwise
    ``None``. ``stop`` returns ``True`` only when it initiates a transition.
    ``owner_cleanup_complete`` returns ``True`` only for a matching, currently
    awaited cleanup result with a literal Boolean outcome.
    """

    def __init__(
        self,
        *,
        backend: _ObservationLeaseBackend,
        sink: _StatusSink,
    ) -> None:
        self._backend = backend
        self._sink = sink
        self._lock = RLock()
        self._status = ObservationLeaseStatus(
            ObservationLeaseState.NOT_REQUESTED,
            ObservationLeaseReason.NOT_REQUESTED,
            False,
        )
        self._generation = 0
        self._acquire_attempted = False
        self._control_thread: int | None = None
        self._stop_requested = False
        self._physical_owned = False
        self._owner_claimed = False
        self._owner_authority = False
        self._owner_cleanup_awaited = False
        self._owner_cleanup_consumed = False
        self._delivery_failed = False
        self._acquire_request_started = False
        self._acquire_request_active = False
        self._acquire_callback_consumed = False
        self._acquire_buffer: object = _NO_DELIVERY
        self._release_request_started = False
        self._release_request_active = False
        self._release_callback_consumed = False
        self._release_buffer: object = _NO_DELIVERY

    @property
    def status(self) -> ObservationLeaseStatus:
        """Return the current sanitized immutable categorical status."""

        with self._lock:
            return self._status

    def request_acquire(self) -> bool:
        """Request the single logical acquisition without blocking."""

        with self._lock:
            if self._status.state is not ObservationLeaseState.NOT_REQUESTED:
                return False
            if self._acquire_attempted:
                return False
            self._acquire_attempted = True
            self._control_thread = get_ident()
            if type(self._generation) is not int or not (
                0 <= self._generation < _MAX_GENERATION
            ):
                self._publish(
                    ObservationLeaseState.ERROR,
                    ObservationLeaseReason.ACQUIRE_ERROR,
                    False,
                )
                return False
            self._generation += 1
            self._publish(
                ObservationLeaseState.ACQUIRING,
                ObservationLeaseReason.ACQUIRE_REQUESTED,
                False,
            )
            if self._status.state is not ObservationLeaseState.ACQUIRING:
                if (
                    self._status.state is ObservationLeaseState.STOPPING
                    and not self._acquire_request_started
                ):
                    self._publish(
                        ObservationLeaseState.STOPPED,
                        ObservationLeaseReason.STOP_REQUESTED,
                        False,
                    )
                return False

            self._acquire_request_started = True
            self._acquire_request_active = True
            try:
                accepted = self._backend.request_acquire(
                    self._generation,
                    self._acquisition_callback,
                )
            except Exception:
                self._acquire_request_active = False
                self._acquire_buffer = _NO_DELIVERY
                self._fail(
                    ObservationLeaseReason.ACQUIRE_ERROR,
                    cleanup_pending=True,
                )
                return False
            self._acquire_request_active = False

            buffered = self._acquire_buffer
            self._acquire_buffer = _NO_DELIVERY
            if type(accepted) is not bool:
                self._fail(
                    ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                    cleanup_pending=True,
                )
                return False
            if accepted is False:
                if buffered is not _NO_DELIVERY:
                    self._fail(
                        ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                        cleanup_pending=True,
                    )
                elif self._status.state not in _TERMINAL_STATES:
                    self._publish(
                        ObservationLeaseState.REFUSED,
                        ObservationLeaseReason.ACQUIRE_REFUSED,
                        False,
                    )
                return False
            if buffered is not _NO_DELIVERY:
                self._process_acquisition_delivery(buffered)
            return True

    def claim_protected_owner(self) -> int | None:
        """Claim protected-owner authority once, returning its private token."""

        with self._lock:
            if self._status.state in _TERMINAL_STATES:
                return None
            if not self._in_control_context():
                self._owner_authority = False
                return None
            if (
                self._status.state is not ObservationLeaseState.ACQUIRED
                or not self._physical_owned
                or not self._owner_authority
                or self._owner_claimed
            ):
                return None
            self._owner_claimed = True
            self._owner_authority = False
            return self._generation

    def stop(self) -> bool:
        """Revoke logical authority and initiate the one legal cleanup path."""

        with self._lock:
            state = self._status.state
            if state in _TERMINAL_STATES or state in {
                ObservationLeaseState.STOPPING,
                ObservationLeaseState.RELEASING,
            }:
                return False
            if (
                state is not ObservationLeaseState.NOT_REQUESTED
                and not self._in_control_context()
            ):
                self._stop_requested = True
                self._owner_authority = False
                return False
            self._stop_requested = True
            self._owner_authority = False
            if state is ObservationLeaseState.NOT_REQUESTED:
                self._publish(
                    ObservationLeaseState.STOPPED,
                    ObservationLeaseReason.STOP_REQUESTED,
                    False,
                )
                return True
            if state is ObservationLeaseState.ACQUIRING:
                self._publish(
                    ObservationLeaseState.STOPPING,
                    ObservationLeaseReason.ACQUIRE_CANCELLATION_PENDING,
                    True,
                )
                return True
            if state is ObservationLeaseState.ACQUIRED:
                if self._owner_claimed:
                    self._owner_cleanup_awaited = True
                    self._publish(
                        ObservationLeaseState.STOPPING,
                        ObservationLeaseReason.OWNER_CLEANUP_PENDING,
                        True,
                    )
                else:
                    self._begin_release()
                return True
            return False

    def owner_cleanup_complete(self, generation: int, succeeded: bool) -> bool:
        """Accept one matching claimed-owner cleanup result after stop."""

        with self._lock:
            if self._status.state in _TERMINAL_STATES:
                return False
            if not _valid_generation(generation) or generation != self._generation:
                return False
            if not self._in_control_context():
                return False
            if (
                self._status.state is not ObservationLeaseState.STOPPING
                or not self._owner_claimed
                or not self._owner_cleanup_awaited
                or self._owner_cleanup_consumed
            ):
                return False
            self._owner_cleanup_consumed = True
            self._owner_cleanup_awaited = False
            if type(succeeded) is not bool:
                self._fail(
                    ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                    cleanup_pending=True,
                )
                return False
            if succeeded is False:
                self._fail(
                    ObservationLeaseReason.OWNER_CLEANUP_ERROR,
                    cleanup_pending=True,
                )
                return True
            self._begin_release()
            return True

    def _acquisition_callback(self, result: object) -> bool:
        try:
            with self._lock:
                if self._status.state in _TERMINAL_STATES:
                    return False
                if type(result) is _AcquisitionResult:
                    if not _valid_generation(result.generation):
                        return False
                    if result.generation != self._generation:
                        return False
                if not self._require_control_context():
                    return False
                if self._acquire_callback_consumed or self._status.state not in {
                    ObservationLeaseState.ACQUIRING,
                    ObservationLeaseState.STOPPING,
                }:
                    return False
                self._acquire_callback_consumed = True
                valid = type(result) is _AcquisitionResult and type(
                    result.outcome
                ) is _AcquisitionOutcome
                if self._acquire_request_active:
                    self._acquire_buffer = result
                    return valid
                if not valid:
                    self._fail(
                        ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                        cleanup_pending=True,
                    )
                    return False
                self._process_acquisition_delivery(result)
                return True
        except Exception:
            return False

    def _process_acquisition_delivery(self, result: object) -> None:
        if self._status.state in _TERMINAL_STATES:
            return
        if type(result) is not _AcquisitionResult or type(
            result.outcome
        ) is not _AcquisitionOutcome:
            self._fail(
                ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                cleanup_pending=True,
            )
            return
        if result.outcome is _AcquisitionOutcome.ACQUIRED:
            self._physical_owned = True
            if self._stop_requested or self._status.state is ObservationLeaseState.STOPPING:
                self._begin_release()
                return
            if self._status.state is not ObservationLeaseState.ACQUIRING:
                return
            self._owner_authority = True
            self._publish(
                ObservationLeaseState.ACQUIRED,
                ObservationLeaseReason.ACQUIRED,
                False,
            )
            return
        self._physical_owned = False
        reason = {
            _AcquisitionOutcome.BUSY: ObservationLeaseReason.BUSY,
            _AcquisitionOutcome.ABANDONED: ObservationLeaseReason.ABANDONED,
            _AcquisitionOutcome.REFUSED: ObservationLeaseReason.ACQUIRE_REFUSED,
        }.get(result.outcome)
        if reason is not None:
            self._publish(ObservationLeaseState.REFUSED, reason, False)
            return
        self._fail(
            ObservationLeaseReason.ACQUIRE_ERROR,
            cleanup_pending=True,
        )

    def _begin_release(self) -> None:
        if self._release_request_started or self._status.state in _TERMINAL_STATES:
            return
        if not self._require_control_context():
            return
        self._owner_authority = False
        self._owner_cleanup_awaited = False
        self._release_request_started = True
        self._publish(
            ObservationLeaseState.RELEASING,
            ObservationLeaseReason.RELEASE_REQUESTED,
            True,
        )
        if self._status.state is not ObservationLeaseState.RELEASING:
            return
        self._release_request_active = True
        try:
            accepted = self._backend.request_release(
                self._generation,
                self._release_callback,
            )
        except Exception:
            self._release_request_active = False
            self._release_buffer = _NO_DELIVERY
            self._fail(
                ObservationLeaseReason.RELEASE_ERROR,
                cleanup_pending=True,
            )
            return
        self._release_request_active = False
        buffered = self._release_buffer
        self._release_buffer = _NO_DELIVERY
        if type(accepted) is not bool:
            self._fail(
                ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                cleanup_pending=True,
            )
            return
        if accepted is False:
            self._fail(
                ObservationLeaseReason.RELEASE_ERROR,
                cleanup_pending=True,
            )
            return
        if buffered is not _NO_DELIVERY:
            self._process_release_delivery(buffered)

    def _release_callback(self, result: object) -> bool:
        try:
            with self._lock:
                if self._status.state in _TERMINAL_STATES:
                    return False
                if type(result) is _ReleaseResult:
                    if not _valid_generation(result.generation):
                        return False
                    if result.generation != self._generation:
                        return False
                if not self._require_control_context():
                    return False
                if (
                    self._release_callback_consumed
                    or self._status.state is not ObservationLeaseState.RELEASING
                ):
                    return False
                self._release_callback_consumed = True
                valid = type(result) is _ReleaseResult and type(
                    result.outcome
                ) is _ReleaseOutcome
                if self._release_request_active:
                    self._release_buffer = result
                    return valid
                if not valid:
                    self._fail(
                        ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                        cleanup_pending=True,
                    )
                    return False
                self._process_release_delivery(result)
                return True
        except Exception:
            return False

    def _process_release_delivery(self, result: object) -> None:
        if self._status.state is not ObservationLeaseState.RELEASING:
            return
        if type(result) is not _ReleaseResult or type(
            result.outcome
        ) is not _ReleaseOutcome:
            self._fail(
                ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                cleanup_pending=True,
            )
            return
        if result.outcome is _ReleaseOutcome.ERROR:
            self._fail(
                ObservationLeaseReason.RELEASE_ERROR,
                cleanup_pending=True,
            )
            return
        self._physical_owned = False
        if self._delivery_failed:
            self._set_status_without_delivery(
                ObservationLeaseState.ERROR,
                ObservationLeaseReason.DELIVERY_ERROR,
                False,
            )
            return
        self._publish(
            ObservationLeaseState.STOPPED,
            ObservationLeaseReason.RELEASED,
            False,
        )

    def _require_control_context(self) -> bool:
        if self._in_control_context():
            return True
        cleanup_pending = (
            self._acquire_request_started
            or self._physical_owned
            or self._status.cleanup_pending
        )
        self._owner_authority = False
        self._set_status_without_delivery(
            ObservationLeaseState.ERROR,
            ObservationLeaseReason.CONTROL_CONTEXT_ERROR,
            cleanup_pending,
        )
        return False

    def _in_control_context(self) -> bool:
        return self._control_thread is None or get_ident() == self._control_thread

    def _fail(
        self,
        reason: ObservationLeaseReason,
        *,
        cleanup_pending: bool,
    ) -> None:
        if self._status.state in _TERMINAL_STATES:
            return
        self._owner_authority = False
        self._publish(ObservationLeaseState.ERROR, reason, cleanup_pending)

    def _publish(
        self,
        state: ObservationLeaseState,
        reason: ObservationLeaseReason,
        cleanup_pending: bool,
    ) -> bool:
        if self._status.state in _TERMINAL_STATES:
            return False
        status = ObservationLeaseStatus(state, reason, cleanup_pending)
        self._status = status
        try:
            self._sink(status)
        except Exception:
            self._handle_sink_failure(status)
            return False
        return self._status is status

    def _handle_sink_failure(self, delivered: ObservationLeaseStatus) -> None:
        self._delivery_failed = True
        self._owner_authority = False
        if self._status is not delivered:
            return
        state = delivered.state
        if state is ObservationLeaseState.ACQUIRING:
            pending = self._acquire_request_started
            self._set_status_without_delivery(
                ObservationLeaseState.ERROR,
                ObservationLeaseReason.DELIVERY_ERROR,
                pending,
            )
            return
        if state is ObservationLeaseState.ACQUIRED:
            self._stop_requested = True
            if self._owner_claimed:
                self._owner_cleanup_awaited = True
                self._set_status_without_delivery(
                    ObservationLeaseState.STOPPING,
                    ObservationLeaseReason.DELIVERY_ERROR,
                    True,
                )
            else:
                self._begin_release()
            return
        if state in {
            ObservationLeaseState.STOPPING,
            ObservationLeaseState.RELEASING,
        }:
            self._set_status_without_delivery(
                state,
                ObservationLeaseReason.DELIVERY_ERROR,
                True,
            )
            return
        if state is ObservationLeaseState.REFUSED:
            self._set_status_without_delivery(
                ObservationLeaseState.ERROR,
                ObservationLeaseReason.DELIVERY_ERROR,
                False,
            )
            return
        # Completed cleanup and existing terminal errors are never rewritten.

    def _set_status_without_delivery(
        self,
        state: ObservationLeaseState,
        reason: ObservationLeaseReason,
        cleanup_pending: bool,
    ) -> None:
        if self._status.state in _TERMINAL_STATES:
            return
        self._status = ObservationLeaseStatus(state, reason, cleanup_pending)
