"""Prevalidated, foreground-gated, armed one-shot coordinator for 3E-C."""

from __future__ import annotations

from collections.abc import Callable
import math
from pathlib import Path
import time
from typing import Protocol

from dragonsword_accessibility.memory.active_slot import (
    ActiveSlotObservationProfile,
    ObservationProfileFormatError,
)
from dragonsword_accessibility.memory.build_validation import (
    BuildValidationResult,
    BuildValidationSession,
    ExecutableLocator,
    validate_build,
)
from dragonsword_accessibility.memory.combo_component import (
    ComboVerifierProfile,
    ComboVerifierProfileFormatError,
)
from dragonsword_accessibility.memory.combo_signal_candidates import (
    ComboSignalCandidateProfile,
    ComboSignalCandidateProfileFormatError,
)
from dragonsword_accessibility.memory.inactive_combo_signal_candidates import (
    observe_inactive_combo_signal_candidates,
)
from dragonsword_accessibility.memory.process import ReadOnlyHandleBackend
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationResult,
    verify_read_path,
)
from dragonsword_accessibility.memory.reader import (
    MemoryReader,
    ValidatedProcessMemoryReader,
)
from dragonsword_accessibility.models import (
    ArmedInactiveComboReason,
    ArmedInactiveComboResult,
    ArmedInactiveComboState,
    AudibleCueStatus,
    BuildValidationState,
    ComboSampleStability,
    ForegroundGateReason,
    ForegroundGateStatus,
    InactiveComboSignalCandidateResult,
    InactiveComboSignalCandidateStatus,
)
from dragonsword_accessibility.services.windows_coordination import (
    AudibleCueService,
    ForegroundIdentityService,
)


READY_WINDOW_MS = 60_000
COUNTDOWN_MS = 2_000
MAX_TIMER_LATENESS_MS = 250
MAX_TRANSACTION_MS = 1_000


class SingleShotTimer(Protocol):
    def start(self, milliseconds: int) -> None: ...

    def stop(self) -> None: ...

    @property
    def is_active(self) -> bool: ...

    @property
    def is_single_shot(self) -> bool: ...


TimerFactory = Callable[[Callable[[], None]], SingleShotTimer]
ReaderFactory = Callable[[BuildValidationSession], MemoryReader]
Clock = Callable[[], float]
ReadPathVerifier = Callable[
    [BuildValidationSession, ReaderFactory], ReadPathVerificationResult
]
InactiveObserver = Callable[
    [
        BuildValidationSession,
        ReadPathVerificationResult,
        ActiveSlotObservationProfile,
        ComboVerifierProfile,
        ComboSignalCandidateProfile,
        object,
        ReaderFactory,
    ],
    InactiveComboSignalCandidateResult,
]


_TERMINAL_STATES = frozenset({
    ArmedInactiveComboState.COMPLETED,
    ArmedInactiveComboState.REFUSED,
    ArmedInactiveComboState.CANCELLED,
    ArmedInactiveComboState.EXPIRED,
    ArmedInactiveComboState.ERROR,
})

_ALLOWED_TRANSITIONS = {
    ArmedInactiveComboState.NOT_REQUESTED: {ArmedInactiveComboState.VALIDATING},
    ArmedInactiveComboState.VALIDATING: {
        ArmedInactiveComboState.READY,
        ArmedInactiveComboState.REFUSED,
        ArmedInactiveComboState.ERROR,
    },
    ArmedInactiveComboState.READY: {
        ArmedInactiveComboState.COUNTDOWN,
        ArmedInactiveComboState.REFUSED,
        ArmedInactiveComboState.CANCELLED,
        ArmedInactiveComboState.EXPIRED,
        ArmedInactiveComboState.ERROR,
    },
    ArmedInactiveComboState.COUNTDOWN: {
        ArmedInactiveComboState.RUNNING,
        ArmedInactiveComboState.CANCELLED,
        ArmedInactiveComboState.REFUSED,
        ArmedInactiveComboState.EXPIRED,
        ArmedInactiveComboState.ERROR,
    },
    ArmedInactiveComboState.RUNNING: {
        ArmedInactiveComboState.COMPLETED,
        ArmedInactiveComboState.REFUSED,
        ArmedInactiveComboState.ERROR,
    },
}


class ArmedInactiveComboCoordinator:
    """Own one timer and coordinate at most one unchanged 3E-C transaction."""

    def __init__(
        self,
        *,
        timer_factory: TimerFactory,
        clock: Clock,
        foreground_service: ForegroundIdentityService,
        cue_service: AudibleCueService,
        reader_factory: ReaderFactory = ValidatedProcessMemoryReader,
        read_path_verifier: ReadPathVerifier = verify_read_path,
        inactive_observer: InactiveObserver = observe_inactive_combo_signal_candidates,
        global_hotkey_mode: bool = False,
    ) -> None:
        self._clock = clock
        self._foreground_service = foreground_service
        self._cue_service = cue_service
        self._reader_factory = reader_factory
        self._read_path_verifier = read_path_verifier
        self._inactive_observer = inactive_observer
        self._global_hotkey_mode = global_hotkey_mode
        self._timer = timer_factory(self._timer_delivered)
        if not self._timer.is_single_shot:
            raise ValueError("Armed diagnostic timer must always be single-shot.")
        self._state = ArmedInactiveComboState.NOT_REQUESTED
        self._reason = ArmedInactiveComboReason.NOT_REQUESTED
        self._state_history = [self._state]
        self._selected_slot: int | None = None
        self._requested_slot: int | None = None
        self._active_profile: ActiveSlotObservationProfile | None = None
        self._combo_profile: ComboVerifierProfile | None = None
        self._signal_profile: ComboSignalCandidateProfile | None = None
        self._session = BuildValidationSession(BuildValidationResult.not_configured())
        self._verification = ReadPathVerificationResult.not_requested()
        self._schedule: str | None = None
        self._deadline: float | None = None
        self._ui_ready = False
        self._attempt_consumed = False
        self._handle_closed = False
        self._proof_stability = ComboSampleStability.NOT_OBSERVED
        self._candidate_a: int | None = None
        self._candidate_b: int | None = None
        self._transaction_ms: int | None = None
        self._foreground_status = ForegroundGateStatus.NOT_CHECKED
        self._foreground_reason = ForegroundGateReason.NOT_CHECKED
        self._cue_status = AudibleCueStatus.NOT_EMITTED
        self._listeners: list[Callable[[], None]] = []
        self._terminal_listeners: list[Callable[[], bool]] = []
        self._terminal_in_progress = False
        self._physical_cleanup_result: bool | None = None
        self._close_result: bool | None = None

    @property
    def session(self) -> BuildValidationSession:
        return self._session

    @property
    def state_history(self) -> tuple[ArmedInactiveComboState, ...]:
        return tuple(self._state_history)

    @property
    def read_path_verification(self) -> ReadPathVerificationResult:
        return self._verification

    @property
    def timer(self) -> SingleShotTimer:
        return self._timer

    def prepare(
        self,
        *,
        build_profile_path: Path | None,
        active_profile_path: Path | None,
        combo_profile_path: Path | None,
        signal_profile_path: Path | None,
        inactive_party_slot: object,
        locator: ExecutableLocator,
        handle_backend: ReadOnlyHandleBackend,
    ) -> None:
        self._transition(
            ArmedInactiveComboState.VALIDATING,
            ArmedInactiveComboReason.VALIDATING,
        )
        if (
            build_profile_path is None
            or active_profile_path is None
            or combo_profile_path is None
            or signal_profile_path is None
            or not _valid_party_slot(inactive_party_slot)
        ):
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.PREREQUISITE_REQUIRED,
            )
            return
        self._requested_slot = inactive_party_slot
        try:
            active_profile = ActiveSlotObservationProfile.load(active_profile_path)
            combo_profile = ComboVerifierProfile.load(combo_profile_path)
            signal_profile = ComboSignalCandidateProfile.load(signal_profile_path)
        except (
            ObservationProfileFormatError,
            ComboVerifierProfileFormatError,
            ComboSignalCandidateProfileFormatError,
        ):
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.PROFILE_INVALID,
            )
            return
        except Exception:
            self._terminal(
                ArmedInactiveComboState.ERROR,
                ArmedInactiveComboReason.UNEXPECTED_FAILURE,
            )
            return

        try:
            self._session = validate_build(
                build_profile_path,
                locator,
                handle_backend,
            )
        except Exception:
            self._terminal(
                ArmedInactiveComboState.ERROR,
                ArmedInactiveComboReason.BUILD_ERROR,
            )
            return
        if not self._session.result.accepted:
            state = (
                ArmedInactiveComboState.ERROR
                if self._session.result.state is BuildValidationState.ERROR
                else ArmedInactiveComboState.REFUSED
            )
            reason = (
                ArmedInactiveComboReason.BUILD_ERROR
                if state is ArmedInactiveComboState.ERROR
                else ArmedInactiveComboReason.BUILD_REFUSED
            )
            self._terminal(state, reason)
            return
        digest = self._session.result.executable_sha256
        if (
            digest is None
            or active_profile.build_executable_sha256 != digest
            or combo_profile.build_executable_sha256 != digest
            or signal_profile.build_executable_sha256 != digest
            or self._session.process is None
            or self._session.process.closed
            or self._session.result.identity is None
        ):
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.PROFILE_INVALID,
            )
            return
        self._active_profile = active_profile
        self._combo_profile = combo_profile
        self._signal_profile = signal_profile
        self._transition(
            ArmedInactiveComboState.READY,
            ArmedInactiveComboReason.READY,
        )

    def add_state_listener(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def add_terminal_listener(self, listener: Callable[[], bool]) -> None:
        self._terminal_listeners.append(listener)

    def setup_error(self) -> None:
        if self._state is not ArmedInactiveComboState.NOT_REQUESTED:
            return
        self._transition(
            ArmedInactiveComboState.VALIDATING,
            ArmedInactiveComboReason.VALIDATING,
        )
        self._terminal(
            ArmedInactiveComboState.ERROR,
            ArmedInactiveComboReason.BUILD_ERROR,
        )

    def refuse_prerequisites(self) -> None:
        if self._state is not ArmedInactiveComboState.NOT_REQUESTED:
            return
        self._transition(
            ArmedInactiveComboState.VALIDATING,
            ArmedInactiveComboReason.VALIDATING,
        )
        self._terminal(
            ArmedInactiveComboState.REFUSED,
            ArmedInactiveComboReason.PREREQUISITE_REQUIRED,
        )

    def ui_ready(self) -> None:
        if self._state is not ArmedInactiveComboState.READY or self._ui_ready:
            return
        self._ui_ready = True
        try:
            self._deadline = self._clock_now() + READY_WINDOW_MS / 1000
            self._schedule = "ready-expiry"
            self._timer.start(READY_WINDOW_MS)
        except Exception:
            self._terminal(
                ArmedInactiveComboState.EXPIRED,
                ArmedInactiveComboReason.EXPIRED,
            )
            return
        self._notify()

    def arm(self) -> bool:
        if self._global_hotkey_mode:
            return False
        if (
            self._state is not ArmedInactiveComboState.READY
            or not self._ui_ready
            or self._schedule != "ready-expiry"
            or self._attempt_consumed
        ):
            return False
        try:
            ready_deadline = self._deadline
            ready_expired = (
                ready_deadline is None or self._clock_now() >= ready_deadline
            )
        except Exception:
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.UNEXPECTED_FAILURE,
            )
            return False
        if ready_expired:
            self._terminal(
                ArmedInactiveComboState.EXPIRED,
                ArmedInactiveComboReason.EXPIRED,
            )
            return False
        return self._start_countdown()

    def global_registration_ready(self) -> bool:
        """Recheck READY without changing or extending its original deadline."""
        if (
            not self._global_hotkey_mode
            or self._state is not ArmedInactiveComboState.READY
            or not self._ui_ready
            or self._schedule != "ready-expiry"
            or not self._timer.is_active
            or self._attempt_consumed
        ):
            return False
        try:
            deadline = self._deadline
            expired = deadline is None or self._clock_now() >= deadline
        except Exception:
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.UNEXPECTED_FAILURE,
            )
            return False
        if expired:
            self._terminal(
                ArmedInactiveComboState.EXPIRED,
                ArmedInactiveComboReason.EXPIRED,
            )
            return False
        identity = self._session.result.identity
        process = self._session.process
        if (
            not self._session.result.accepted
            or identity is None
            or process is None
            or process.closed
        ):
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.IDENTITY_CHANGED,
            )
            return False
        return True

    def global_arm(self) -> bool:
        """Accept one global request only while DragonSword is foreground."""
        if not self.global_registration_ready():
            return False
        identity = self._session.result.identity
        assert identity is not None
        try:
            foreground = self._foreground_service.check(identity.process_id)
        except Exception:
            foreground = None
        if foreground is None or not foreground.matched:
            self._foreground_status = ForegroundGateStatus.PRECHECK_REFUSED
            self._foreground_reason = (
                foreground.reason
                if foreground is not None
                else ForegroundGateReason.UNEXPECTED_FAILURE
            )
            self._attempt_consumed = True
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.FOREGROUND_PRECHECK_FAILED,
            )
            return False
        return self._start_countdown()

    def refuse_global_hotkeys(self, *, error: bool) -> None:
        if not self._global_hotkey_mode or self._state in _TERMINAL_STATES:
            return
        self._terminal(
            ArmedInactiveComboState.ERROR if error else ArmedInactiveComboState.REFUSED,
            (
                ArmedInactiveComboReason.UNEXPECTED_FAILURE
                if error
                else ArmedInactiveComboReason.PREREQUISITE_REQUIRED
            ),
        )

    def _start_countdown(self) -> bool:
        self._attempt_consumed = True
        try:
            self._timer.stop()
            self._deadline = self._clock_now() + COUNTDOWN_MS / 1000
            self._schedule = "countdown"
            self._transition(
                ArmedInactiveComboState.COUNTDOWN,
                ArmedInactiveComboReason.COUNTDOWN,
            )
            self._timer.start(COUNTDOWN_MS)
        except Exception:
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.UNEXPECTED_FAILURE,
            )
            return False
        return True

    def cancel(self) -> bool:
        if self._state not in {
            ArmedInactiveComboState.READY,
            ArmedInactiveComboState.COUNTDOWN,
        }:
            return False
        self._attempt_consumed = True
        self._terminal(
            ArmedInactiveComboState.CANCELLED,
            ArmedInactiveComboReason.CANCELLED,
        )
        return True

    def close(self) -> bool:
        """Perform final one-shot cleanup and cache its literal result."""

        if self._close_result is not None:
            return self._close_result
        if self._state in {
            ArmedInactiveComboState.READY,
            ArmedInactiveComboState.COUNTDOWN,
        }:
            self._terminal(
                ArmedInactiveComboState.CANCELLED,
                ArmedInactiveComboReason.CANCELLED,
            )
        elif self._physical_cleanup_result is None:
            cleanup_ok = self._perform_physical_cleanup()
            if not cleanup_ok and self._state not in _TERMINAL_STATES:
                self._state = ArmedInactiveComboState.ERROR
                self._reason = ArmedInactiveComboReason.UNEXPECTED_FAILURE
                self._state_history.append(self._state)
                self._notify()
        self._listeners.clear()
        self._close_result = self._physical_cleanup_result is True
        return self._close_result

    def result(self) -> ArmedInactiveComboResult:
        return ArmedInactiveComboResult(
            self._state,
            self._reason,
            self._selected_slot,
            self._proof_stability,
            self._candidate_a,
            self._candidate_b,
            self._transaction_ms,
            self._foreground_status,
            self._foreground_reason,
            self._cue_status,
        )

    def _timer_delivered(self) -> None:
        if self._state in _TERMINAL_STATES:
            return
        if (
            self._state is ArmedInactiveComboState.READY
            and self._schedule == "ready-expiry"
        ):
            self._attempt_consumed = True
            self._terminal(
                ArmedInactiveComboState.EXPIRED,
                ArmedInactiveComboReason.EXPIRED,
            )
            return
        if (
            self._state is not ArmedInactiveComboState.COUNTDOWN
            or self._schedule != "countdown"
            or self._deadline is None
        ):
            return
        try:
            lateness_ms = (self._clock_now() - self._deadline) * 1000
        except Exception:
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.UNEXPECTED_FAILURE,
            )
            return
        if lateness_ms < 0:
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.TIMER_EARLY,
            )
            return
        if lateness_ms > MAX_TIMER_LATENESS_MS:
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.TIMER_LATE,
            )
            return
        self._transition(
            ArmedInactiveComboState.RUNNING,
            ArmedInactiveComboReason.RUNNING,
        )
        try:
            self._run_transaction()
        except Exception:
            self._terminal(
                ArmedInactiveComboState.ERROR,
                ArmedInactiveComboReason.UNEXPECTED_FAILURE,
            )

    def _run_transaction(self) -> None:
        try:
            identity = self._session.result.identity
            process = self._session.process
            if (
                not self._session.result.accepted
                or identity is None
                or process is None
                or process.closed
            ):
                self._terminal(
                    ArmedInactiveComboState.REFUSED,
                    ArmedInactiveComboReason.IDENTITY_CHANGED,
                )
                return
            process.verify_identity(identity)
        except Exception:
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.IDENTITY_CHANGED,
            )
            return

        precheck = self._foreground_service.check(identity.process_id)
        if not precheck.matched:
            self._foreground_status = ForegroundGateStatus.PRECHECK_REFUSED
            self._foreground_reason = precheck.reason
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.FOREGROUND_PRECHECK_FAILED,
            )
            return
        self._foreground_status = ForegroundGateStatus.MATCHED
        self._foreground_reason = ForegroundGateReason.MATCHED

        cue = self._cue_service.emit()
        if not cue.emitted:
            self._cue_status = AudibleCueStatus.FAILED
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.CUE_FAILED,
            )
            return
        self._cue_status = AudibleCueStatus.EMITTED

        try:
            started = self._clock_now()
            verification = self._read_path_verifier(
                self._session,
                self._reader_factory,
            )
            self._verification = verification
            if not verification.verified:
                self._terminal(
                    ArmedInactiveComboState.REFUSED,
                    ArmedInactiveComboReason.READ_PATH_FAILED,
                )
                return
            assert self._active_profile is not None
            assert self._combo_profile is not None
            assert self._signal_profile is not None
            observation = self._inactive_observer(
                self._session,
                verification,
                self._active_profile,
                self._combo_profile,
                self._signal_profile,
                self._requested_slot,
                self._reader_factory,
            )
            postcheck = self._foreground_service.check(identity.process_id)
            finished = self._clock_now()
        except Exception:
            self._terminal(
                ArmedInactiveComboState.ERROR,
                ArmedInactiveComboReason.UNEXPECTED_FAILURE,
            )
            return

        if not postcheck.matched:
            self._foreground_status = ForegroundGateStatus.POSTCHECK_REFUSED
            self._foreground_reason = postcheck.reason
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.FOREGROUND_POSTCHECK_FAILED,
            )
            return
        elapsed_ms = (finished - started) * 1000
        if elapsed_ms < 0 or elapsed_ms > MAX_TRANSACTION_MS:
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.TRANSACTION_EXPIRED,
            )
            return
        if (
            observation.status is not InactiveComboSignalCandidateStatus.OBSERVED
            or observation.selected_party_slot != self._requested_slot
            or observation.proof_stability is not ComboSampleStability.STABLE
            or not _valid_candidate(observation.candidate_a)
            or not _valid_candidate(observation.candidate_b)
        ):
            self._terminal(
                ArmedInactiveComboState.REFUSED,
                ArmedInactiveComboReason.OBSERVATION_FAILED,
            )
            return
        self._proof_stability = observation.proof_stability
        self._selected_slot = observation.selected_party_slot
        self._candidate_a = observation.candidate_a
        self._candidate_b = observation.candidate_b
        self._transaction_ms = int(round(elapsed_ms))
        self._terminal(
            ArmedInactiveComboState.COMPLETED,
            ArmedInactiveComboReason.COMPLETED,
        )

    def _clock_now(self) -> float:
        value = self._clock()
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise RuntimeError("Monotonic clock returned an invalid value.")
        return float(value)

    def _terminal(
        self,
        state: ArmedInactiveComboState,
        reason: ArmedInactiveComboReason,
    ) -> None:
        if self._state in _TERMINAL_STATES or self._terminal_in_progress:
            return
        self._terminal_in_progress = True
        self._attempt_consumed = True
        try:
            cleanup_ok = self._perform_physical_cleanup()
            if not cleanup_ok:
                state = ArmedInactiveComboState.ERROR
                reason = ArmedInactiveComboReason.UNEXPECTED_FAILURE
            self._schedule = None
            self._deadline = None
            if state is not ArmedInactiveComboState.COMPLETED:
                self._selected_slot = None
                self._proof_stability = ComboSampleStability.NOT_OBSERVED
                self._candidate_a = None
                self._candidate_b = None
                self._transaction_ms = None
            self._transition(state, reason)
        finally:
            self._terminal_in_progress = False

    def _perform_physical_cleanup(self) -> bool:
        if self._physical_cleanup_result is not None:
            return self._physical_cleanup_result
        cleanup_ok = True
        listeners = tuple(self._terminal_listeners)
        self._terminal_listeners.clear()
        for listener in listeners:
            try:
                cleanup_ok = (listener() is True) and cleanup_ok
            except Exception:
                cleanup_ok = False
        try:
            self._timer.stop()
        except Exception:
            cleanup_ok = False
        cleanup_ok = self._close_handle() and cleanup_ok
        self._physical_cleanup_result = cleanup_ok
        return cleanup_ok

    def _close_handle(self) -> bool:
        if self._handle_closed:
            return True
        self._handle_closed = True
        try:
            self._session.close()
        except Exception:
            return False
        return True

    def _transition(
        self,
        state: ArmedInactiveComboState,
        reason: ArmedInactiveComboReason,
    ) -> None:
        if self._state in _TERMINAL_STATES:
            return
        allowed = _ALLOWED_TRANSITIONS.get(self._state, set())
        if state not in allowed:
            raise RuntimeError("Invalid armed diagnostic state transition.")
        self._state = state
        self._reason = reason
        self._state_history.append(state)
        self._notify()

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception:
                continue


def _valid_party_slot(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 3


def _valid_candidate(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and -128 <= value <= 127
    )


def monotonic_clock() -> float:
    return time.monotonic()
