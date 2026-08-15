"""Explicit production runtime for the bounded target-lock monitor.

This module wires the approved P6 policy to B1 and P4 only when the dedicated
CLI mode imports and constructs it.  It does not acquire the observation lease,
select profile paths, publish Automation A facts, or provide any input path.
"""

from __future__ import annotations

from collections.abc import Callable
from threading import Thread
import time

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot

from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    BuildValidationSession,
    ExecutableIdentityError,
    validate_loaded_profile,
)
from dragonsword_accessibility.memory.process import ProcessAccessError
from dragonsword_accessibility.memory.read_path import verify_read_path
from dragonsword_accessibility.memory.reader import ValidatedProcessMemoryReader
from dragonsword_accessibility.memory.active_slot import ActiveSlotObservationProfile
from dragonsword_accessibility.memory.target_lock import (
    TargetObservationProfile,
    observe_target_lock,
)
from dragonsword_accessibility.models import (
    ForegroundGateReason,
    TargetLockFact,
    TargetLockMonitorReason,
    TargetLockMonitorStatus,
)
from dragonsword_accessibility.services.target_lock_monitor import (
    APPROVED_TARGET_LOCK_MONITOR_POLICY,
    TargetLockMonitorCoordinator,
    _ScheduledTickToken,
)
from dragonsword_accessibility.services.target_lock_session_worker import (
    TargetLockSessionWorker,
    _ForegroundCheckOutcome,
    _ForegroundCheckResult,
    _IdentityCheckOutcome,
    _IdentityCheckResult,
)
from dragonsword_accessibility.services.windows_coordination import (
    ForegroundCheckResult,
    ForegroundCheckStatus,
)


_MAX_QT_TIMER_MS = (1 << 31) - 1


class QtTargetLockScheduler(QObject):
    """Own one precise Qt single-shot token on the control thread."""

    def __init__(self) -> None:
        super().__init__()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._deliver)
        self._token: _ScheduledTickToken | None = None
        self._callback: Callable[[object], None] | None = None

    def schedule(
        self,
        delay_ns: int,
        token: _ScheduledTickToken,
        callback: Callable[[object], None],
    ) -> bool:
        if (
            type(delay_ns) is not int
            or delay_ns <= 0
            or type(token) is not _ScheduledTickToken
            or not callable(callback)
            or self._token is not None
            or self._timer.isActive()
        ):
            return False
        milliseconds = (delay_ns + 999_999) // 1_000_000
        if milliseconds <= 0 or milliseconds > _MAX_QT_TIMER_MS:
            return False
        self._token = token
        self._callback = callback
        self._timer.start(milliseconds)
        if not self._timer.isActive():
            self._token = None
            self._callback = None
            return False
        return True

    def cancel(self, token: _ScheduledTickToken) -> None:
        if type(token) is not _ScheduledTickToken or token != self._token:
            return
        self._timer.stop()
        self._token = None
        self._callback = None

    @Slot()
    def _deliver(self) -> None:
        token = self._token
        callback = self._callback
        self._token = None
        self._callback = None
        if token is not None and callback is not None:
            callback(token)


class QtTargetLockControlDispatcher(QObject):
    """Queue P4 deliveries onto the owning Qt control thread."""

    requested = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.requested.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    def __call__(self, delivery: Callable[[], None]) -> bool:
        if not callable(delivery):
            return False
        try:
            self.requested.emit(delivery)
        except Exception:
            return False
        return True

    @Slot(object)
    def _deliver(self, delivery: object) -> None:
        if callable(delivery):
            delivery()


class TargetLockMonitorRuntime:
    """Retain one B1 coordinator and one lazily constructed P4 worker."""

    def __init__(
        self,
        *,
        profile: BuildProfile,
        active_profile: ActiveSlotObservationProfile,
        target_profile: TargetObservationProfile,
        locator: object,
        handle_backend: object,
        foreground_service: object,
        reader_factory: Callable[..., object] = ValidatedProcessMemoryReader,
        thread_factory: Callable[[Callable[[], None]], Thread] | None = None,
        monotonic_clock: Callable[[], int] = time.monotonic_ns,
        scheduler: object | None = None,
        control_dispatcher: object | None = None,
        worker_factory: Callable[[], object] | None = None,
        retain_status_history: bool = True,
        sink: Callable[[TargetLockMonitorStatus, TargetLockFact | None], None],
    ) -> None:
        if type(profile) is not BuildProfile:
            raise TypeError("profile must be a BuildProfile")
        if type(active_profile) is not ActiveSlotObservationProfile:
            raise TypeError("active_profile must be an ActiveSlotObservationProfile")
        if type(target_profile) is not TargetObservationProfile:
            raise TypeError("target_profile must be a TargetObservationProfile")
        if not callable(monotonic_clock) or not callable(sink):
            raise TypeError("clock and sink must be callable")
        if type(retain_status_history) is not bool:
            raise TypeError("retain_status_history must be a bool")
        if profile.executable_sha256 != active_profile.build_executable_sha256:
            raise ValueError("active profile build declaration differs")
        if profile.executable_sha256 != target_profile.build_executable_sha256:
            raise ValueError("target profile build declaration differs")

        self._profile = profile
        self._active_profile = active_profile
        self._target_profile = target_profile
        self._locator = locator
        self._handle_backend = handle_backend
        self._foreground_service = foreground_service
        self._reader_factory = reader_factory
        self._thread_factory = thread_factory or (
            lambda target: Thread(target=target, name="target-lock-monitor-worker")
        )
        self._clock = monotonic_clock
        self._sink = sink
        self._scheduler = scheduler or QtTargetLockScheduler()
        self._dispatcher = control_dispatcher or QtTargetLockControlDispatcher()
        self._external_worker_factory = worker_factory
        self._worker_constructed = False
        self._status: TargetLockMonitorStatus | None = None
        self._fact: TargetLockFact | None = None
        self._coordinator = TargetLockMonitorCoordinator(
            policy=APPROVED_TARGET_LOCK_MONITOR_POLICY,
            clock=self._clock,
            scheduler=self._scheduler,  # type: ignore[arg-type]
            worker_factory=self._new_worker,
            sink=self._publish,
            retain_status_history=retain_status_history,
        )

    @property
    def status(self) -> TargetLockMonitorStatus:
        return self._coordinator.status

    def current_fact(self) -> TargetLockFact | None:
        return self._coordinator.current_fact()

    def start(self, *, session_generation: int) -> bool:
        return self._coordinator.start(session_generation=session_generation)

    def stop(self, reason: TargetLockMonitorReason) -> bool:
        return self._coordinator.stop(reason)

    def _new_worker(self) -> object:
        if self._worker_constructed:
            raise RuntimeError("A monitor worker was already constructed.")
        self._worker_constructed = True
        if self._external_worker_factory is not None:
            return self._external_worker_factory()

        def session_factory(profile: BuildProfile) -> BuildValidationSession:
            return validate_loaded_profile(profile, self._locator, self._handle_backend)

        def identity_factory() -> Callable[[BuildValidationSession], _IdentityCheckResult]:
            def check(session: BuildValidationSession) -> _IdentityCheckResult:
                if type(session) is not BuildValidationSession:
                    return _IdentityCheckResult(_IdentityCheckOutcome.ERROR)
                identity = session.result.identity
                process = session.process
                if identity is None or process is None or process.closed:
                    return _IdentityCheckResult(_IdentityCheckOutcome.REFUSED)
                try:
                    process.verify_identity(identity)
                except ExecutableIdentityError:
                    return _IdentityCheckResult(_IdentityCheckOutcome.CHANGED)
                except ProcessAccessError:
                    return _IdentityCheckResult(_IdentityCheckOutcome.PROCESS_EXIT)
                except Exception:
                    return _IdentityCheckResult(_IdentityCheckOutcome.ERROR)
                return _IdentityCheckResult(_IdentityCheckOutcome.STABLE)

            return check

        def foreground_factory() -> Callable[[BuildValidationSession], _ForegroundCheckResult]:
            def check(session: BuildValidationSession) -> _ForegroundCheckResult:
                identity = (
                    session.result.identity
                    if type(session) is BuildValidationSession
                    else None
                )
                if identity is None:
                    return _ForegroundCheckResult(_ForegroundCheckOutcome.ERROR)
                try:
                    result = self._foreground_service.check(identity.process_id)
                except Exception:
                    return _ForegroundCheckResult(_ForegroundCheckOutcome.ERROR)
                if type(result) is not ForegroundCheckResult:
                    return _ForegroundCheckResult(_ForegroundCheckOutcome.ERROR)
                if result.status is ForegroundCheckStatus.MATCHED:
                    return _ForegroundCheckResult(_ForegroundCheckOutcome.MATCHED)
                outcome = {
                    ForegroundGateReason.MISMATCH: _ForegroundCheckOutcome.MISMATCH,
                    ForegroundGateReason.NULL_WINDOW: _ForegroundCheckOutcome.UNAVAILABLE,
                    ForegroundGateReason.ZERO_PROCESS: _ForegroundCheckOutcome.UNAVAILABLE,
                    ForegroundGateReason.UNSUPPORTED_OS: _ForegroundCheckOutcome.UNSUPPORTED,
                    ForegroundGateReason.API_FAILURE: _ForegroundCheckOutcome.ERROR,
                    ForegroundGateReason.UNEXPECTED_FAILURE: _ForegroundCheckOutcome.ERROR,
                }.get(result.reason, _ForegroundCheckOutcome.ERROR)
                return _ForegroundCheckResult(outcome)

            return check

        return TargetLockSessionWorker(
            profile=self._profile,
            thread_factory=self._thread_factory,
            session_factory=session_factory,
            identity_factory=identity_factory,
            foreground_factory=foreground_factory,
            read_path_factory=lambda: (
                lambda session: verify_read_path(session, self._reader_factory)
            ),
            observation_factory=lambda: (
                lambda session, verification: observe_target_lock(
                    session,
                    verification,
                    self._active_profile,
                    self._target_profile,
                    self._reader_factory,
                )
            ),
            completion_clock=self._clock,
            control_dispatcher=self._dispatcher,  # type: ignore[arg-type]
        )

    def _publish(
        self,
        status: TargetLockMonitorStatus,
        fact: TargetLockFact | None,
    ) -> None:
        if type(status) is not TargetLockMonitorStatus:
            raise TypeError("monitor status is malformed")
        if fact is not None and type(fact) is not TargetLockFact:
            raise TypeError("target-lock fact is malformed")
        self._status = status
        self._fact = fact
        self._sink(status, fact)
