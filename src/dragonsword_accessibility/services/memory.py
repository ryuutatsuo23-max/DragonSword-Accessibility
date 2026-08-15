"""Authoritative read-only game-memory service boundary."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from dragonsword_accessibility.memory.build_validation import (
    BuildValidationResult,
    BuildValidationSession,
)
from dragonsword_accessibility.memory.read_path import ReadPathVerificationResult
from dragonsword_accessibility.models import (
    ActiveSlotObservationResult,
    ArmedInactiveComboResult,
    ComboCorrelationResult,
    ComboCorrelationStatus,
    ComboSignalCandidateResult,
    ComboVerifierResult,
    InactiveComboSignalCandidateResult,
    MemoryStatus,
    TargetLockObservationResult,
)
from dragonsword_accessibility.services.armed_inactive_combo import (
    ArmedInactiveComboCoordinator,
)


class GameMemoryService(Protocol):
    """Expose interpreted state without exposing mutable process access."""

    def status(self) -> MemoryStatus: ...

    def close(self) -> bool: ...

    def armed_ui_ready(self) -> None: ...

    def arm_inactive_combo(self) -> bool: ...

    def global_arm_inactive_combo(self) -> bool: ...

    def global_hotkey_registration_ready(self) -> bool: ...

    def refuse_global_hotkeys(self, *, error: bool) -> None: ...

    def cancel_armed_inactive_combo(self) -> bool: ...

    def add_armed_state_listener(self, listener: Callable[[], None]) -> None: ...

    def add_armed_terminal_listener(self, listener: Callable[[], bool]) -> None: ...


class BuildValidationMemoryService:
    """Expose diagnostics without making authoritative combat state available."""

    def __init__(
        self,
        session: BuildValidationSession | None = None,
        read_path_verification: ReadPathVerificationResult | None = None,
        active_slot_observation: ActiveSlotObservationResult | None = None,
        target_lock_observation: TargetLockObservationResult | None = None,
        combo_verification: ComboVerifierResult | None = None,
        combo_signal_candidates: ComboSignalCandidateResult | None = None,
        inactive_combo_signal_candidates: InactiveComboSignalCandidateResult | None = None,
        armed_coordinator: ArmedInactiveComboCoordinator | None = None,
        combo_correlation: ComboCorrelationResult | None = None,
    ) -> None:
        self._session = session or BuildValidationSession(
            BuildValidationResult.not_configured()
        )
        self._read_path_verification = (
            read_path_verification or ReadPathVerificationResult.not_requested()
        )
        self._active_slot_observation = (
            active_slot_observation or ActiveSlotObservationResult.not_requested()
        )
        self._target_lock_observation = (
            target_lock_observation or TargetLockObservationResult.not_requested()
        )
        self._combo_verification = (
            combo_verification or ComboVerifierResult.not_requested()
        )
        self._combo_signal_candidates = (
            combo_signal_candidates or ComboSignalCandidateResult.not_requested()
        )
        self._inactive_combo_signal_candidates = (
            inactive_combo_signal_candidates
            or InactiveComboSignalCandidateResult.not_requested()
        )
        self._combo_correlation = (
            combo_correlation or ComboCorrelationResult.not_requested()
        )
        self._armed_coordinator = armed_coordinator
        self._close_result: bool | None = None

    def status(self) -> MemoryStatus:
        if self._armed_coordinator is not None:
            self._session = self._armed_coordinator.session
            self._read_path_verification = (
                self._armed_coordinator.read_path_verification
            )
        result = self._session.result
        categorical = (
            self._combo_correlation.status
            is not ComboCorrelationStatus.NOT_REQUESTED
        )
        validation_detail = (
            f"{result.reason.value}. Categorical correlation mode withholds "
            "executable paths, digests, catalog contents, and private backend details."
            if categorical
            else
            f"{result.reason.value}. Armed validation details are categorical; "
            "private process identity and backend details are not exposed."
            if self._armed_coordinator is not None
            else f"{result.reason.value}. {result.detail}"
        )
        return MemoryStatus(
            connected=result.accepted and self._session.process is not None,
            build_validation=result.state,
            build_label=(
                "Categorical exact-build session"
                if categorical
                else
                "Armed exact build"
                if self._armed_coordinator is not None
                else result.build_label
            ),
            read_path_verification=self._read_path_verification.state,
            read_path_detail=(
                f"{self._read_path_verification.reason.value}. "
                "Categorical mode withholds private read-path detail."
                if categorical
                else
                f"{self._read_path_verification.reason.value}. "
                f"{self._read_path_verification.detail}"
            ),
            active_slot_observation=self._active_slot_observation,
            target_lock_observation=self._target_lock_observation,
            combo_verification=self._combo_verification,
            combo_signal_candidates=self._combo_signal_candidates,
            inactive_combo_signal_candidates=self._inactive_combo_signal_candidates,
            combo_correlation=self._combo_correlation,
            armed_inactive_combo=(
                self._armed_coordinator.result()
                if self._armed_coordinator is not None
                else ArmedInactiveComboResult.not_requested()
            ),
            state_available=False,
            detail=validation_detail,
        )

    def close(self) -> bool:
        if self._close_result is not None:
            return self._close_result
        cleanup_ok = True
        try:
            if self._armed_coordinator is not None:
                cleanup_ok = self._armed_coordinator.close() is True
            else:
                self._session.close()
        except Exception:
            cleanup_ok = False
        self._close_result = cleanup_ok
        return cleanup_ok

    def armed_ui_ready(self) -> None:
        if self._armed_coordinator is not None:
            self._armed_coordinator.ui_ready()

    def arm_inactive_combo(self) -> bool:
        if self._armed_coordinator is None:
            return False
        return self._armed_coordinator.arm()

    def global_arm_inactive_combo(self) -> bool:
        if self._armed_coordinator is None:
            return False
        return self._armed_coordinator.global_arm()

    def global_hotkey_registration_ready(self) -> bool:
        if self._armed_coordinator is None:
            return False
        return self._armed_coordinator.global_registration_ready()

    def refuse_global_hotkeys(self, *, error: bool) -> None:
        if self._armed_coordinator is not None:
            self._armed_coordinator.refuse_global_hotkeys(error=error)

    def cancel_armed_inactive_combo(self) -> bool:
        if self._armed_coordinator is None:
            return False
        return self._armed_coordinator.cancel()

    def add_armed_state_listener(self, listener: Callable[[], None]) -> None:
        if self._armed_coordinator is not None:
            self._armed_coordinator.add_state_listener(listener)

    def add_armed_terminal_listener(self, listener: Callable[[], bool]) -> None:
        if self._armed_coordinator is not None:
            self._armed_coordinator.add_terminal_listener(listener)


# Compatibility name for callers from the Milestone 1 foundation.
DisconnectedMemoryService = BuildValidationMemoryService
