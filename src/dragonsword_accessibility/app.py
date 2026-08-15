"""Application entry point."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import get_ident
import time

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import QApplication, QMainWindow

from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    BuildValidationResult,
    BuildValidationSession,
    ExecutableIdentityError,
    ExecutableLocator,
    UnsupportedOperatingSystemError,
    ValidationReason,
    validate_build,
)
from dragonsword_accessibility.memory.combo_component import (
    ComboVerifierProfile,
    ComboVerifierProfileFormatError,
    verify_active_combo_component,
)
from dragonsword_accessibility.memory.combo_correlation import (
    ComboCorrelationProfile,
    match_combo_correlation,
)
from dragonsword_accessibility.memory.combo_signal_candidates import (
    ComboSignalCandidateProfile,
    ComboSignalCandidateProfileFormatError,
    observe_combo_signal_candidates,
)
from dragonsword_accessibility.memory.inactive_combo_signal_candidates import (
    observe_inactive_combo_signal_candidates,
)
from dragonsword_accessibility.memory.active_slot import (
    ActiveSlotObservationProfile,
    ObservationProfileFormatError,
    observe_active_slot,
)
from dragonsword_accessibility.memory.process import (
    ProcessAccessError,
    ReadOnlyHandleBackend,
)
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationResult,
    verify_read_path,
)
from dragonsword_accessibility.memory.target_lock import (
    TargetObservationProfile,
    TargetObservationProfileFormatError,
    observe_target_lock,
)
from dragonsword_accessibility.memory.reader import (
    MemoryReader,
    ValidatedProcessMemoryReader,
)
from dragonsword_accessibility.memory.windows import create_windows_backends
from dragonsword_accessibility.models import (
    BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS,
    BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS,
    BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS,
    BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING,
    ActiveSlotObservationResult,
    BuildValidationState,
    ComboCorrelationReason,
    ComboCorrelationResult,
    ComboSignalCandidateResult,
    ComboVerifierResult,
    ForegroundGateReason,
    InactiveComboSignalCandidateResult,
    InterfacePreferences,
    ObservationLeaseReason,
    ObservationLeaseState,
    ReadPathVerificationState,
    TargetLockFact,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
    TargetLockObservationResult,
)
from dragonsword_accessibility.services.input import (
    ActionBindingPreset,
    ControlledBasicAttackInputService,
    DisabledInputService,
    KeyboardLayout,
)
from dragonsword_accessibility.services.configuration import ConfigurationService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.services.armed_inactive_combo import (
    ArmedInactiveComboCoordinator,
    Clock,
    TimerFactory,
    monotonic_clock,
)
from dragonsword_accessibility.services.qt_timer import QtSingleShotTimer
from dragonsword_accessibility.services.global_hotkeys import (
    GlobalObservationHotkeyController,
    HotkeyRegistrar,
    NativeEventApplication,
    WindowsGlobalHotkeyRegistrar,
)
from dragonsword_accessibility.services.observation_lease import (
    ObservationLeaseCoordinator,
)
from dragonsword_accessibility.services.windows_observation_lease import (
    WindowsObservationLeaseBackend,
)
from dragonsword_accessibility.services.windows_coordination import (
    AudibleCueService,
    ForegroundCheckResult,
    ForegroundCheckStatus,
    ForegroundIdentityService,
    WindowsAudibleCueService,
    WindowsForegroundIdentityService,
)
from dragonsword_accessibility.ui.main_window import MainWindow
from dragonsword_accessibility.ui.settings_window import SettingsWindow


_BUSY_MESSAGE = (
    "Live diagnostics refused: another observation session is active."
)
_ABANDONED_MESSAGE = (
    "Live diagnostics refused: prior observation ownership was abandoned."
)
_ACQUIRE_MESSAGE = (
    "Live diagnostics unavailable: safety coordination could not be acquired."
)
_STARTUP_MESSAGE = "Live diagnostics unavailable: protected startup failed."
_CLEANUP_MESSAGE = (
    "Live diagnostics shutdown failed: protected cleanup was not confirmed."
)
_RELEASE_MESSAGE = (
    "Live diagnostics shutdown failed: safety coordination release was not confirmed."
)


class _LiveApplicationError(RuntimeError):
    """Sanitized startup failure already reported by the private owner."""


@dataclass(frozen=True)
class _ValidatedLiveMetadata:
    build_profile: BuildProfile
    active_profile: ActiveSlotObservationProfile | None = None
    target_profile: TargetObservationProfile | None = None
    combo_profile: ComboVerifierProfile | None = None
    signal_profile: ComboSignalCandidateProfile | None = None
    correlation_profile: ComboCorrelationProfile | None = None
    inactive_party_slot: int | None = None
    timing_target_state: str | None = None


class _ProvisionalCleanup:
    """Small one-shot Boolean cleanup stack for incomplete live construction."""

    def __init__(self) -> None:
        self._callbacks: list[Callable[[], bool]] = []
        self._result: bool | None = None

    def push(self, callback: Callable[[], bool]) -> Callable[[], bool]:
        if self._result is not None:
            raise RuntimeError("Construction cleanup is already terminal.")
        self._callbacks.append(callback)
        return callback

    def remove(self, callback: Callable[[], bool]) -> None:
        if self._result is None and callback in self._callbacks:
            self._callbacks.remove(callback)

    def transfer(self) -> None:
        if self._result is not None:
            raise RuntimeError("Construction cleanup is already terminal.")
        self._callbacks.clear()
        self._result = True

    def close(self) -> bool:
        if self._result is not None:
            return self._result
        cleanup_ok = True
        callbacks = tuple(reversed(self._callbacks))
        self._callbacks.clear()
        for callback in callbacks:
            try:
                cleanup_ok = (callback() is True) and cleanup_ok
            except Exception:
                cleanup_ok = False
        self._result = cleanup_ok
        return cleanup_ok


def _live_intent(
    build_profile: Path | None,
    *,
    measure_target_lock_timing_once_requested: bool,
    monitor_target_lock_requested: bool,
    dry_run_basic_attack_requested: bool = False,
    controlled_basic_attack_once_requested: bool = False,
    basic_attack_assist_requested: bool = False,
    verify_read_path_requested: bool,
    observe_active_slot_requested: bool,
    observe_target_lock_requested: bool,
    verify_active_combo_component_requested: bool,
    observe_combo_signal_candidates_requested: bool,
    observe_inactive_combo_signal_candidates_requested: bool,
    arm_inactive_combo_signal_candidates_requested: bool,
    global_observation_hotkey_requested: bool,
    match_combo_correlation_requested: bool,
) -> bool:
    requests = (
        measure_target_lock_timing_once_requested,
        monitor_target_lock_requested,
        dry_run_basic_attack_requested,
        controlled_basic_attack_once_requested,
        basic_attack_assist_requested,
        verify_read_path_requested,
        observe_active_slot_requested,
        observe_target_lock_requested,
        verify_active_combo_component_requested,
        observe_combo_signal_candidates_requested,
        observe_inactive_combo_signal_candidates_requested,
        arm_inactive_combo_signal_candidates_requested,
        global_observation_hotkey_requested,
        match_combo_correlation_requested,
    )
    return build_profile is not None or any(
        type(request) is not bool or request is True for request in requests
    )


def build_engine(
    build_profile: Path | None = None,
    *,
    verify_read_path_requested: bool = False,
    observation_profile: Path | None = None,
    observe_active_slot_requested: bool = False,
    target_observation_profile: Path | None = None,
    observe_target_lock_requested: bool = False,
    combo_verifier_profile: Path | None = None,
    verify_active_combo_component_requested: bool = False,
    combo_signal_candidate_profile: Path | None = None,
    observe_combo_signal_candidates_requested: bool = False,
    combo_correlation_profile: Path | None = None,
    match_combo_correlation_requested: bool = False,
    inactive_party_slot: int | None = None,
    observe_inactive_combo_signal_candidates_requested: bool = False,
    arm_inactive_combo_signal_candidates_requested: bool = False,
    global_observation_hotkey_requested: bool = False,
    locator: ExecutableLocator | None = None,
    handle_backend: ReadOnlyHandleBackend | None = None,
    reader_factory: Callable[[BuildValidationSession], MemoryReader] = (
        ValidatedProcessMemoryReader
    ),
    timer_factory: TimerFactory | None = None,
    clock: Clock = monotonic_clock,
    foreground_service: ForegroundIdentityService | None = None,
    cue_service: AudibleCueService | None = None,
    native_event_application: NativeEventApplication | None = None,
    hotkey_registrar: HotkeyRegistrar | None = None,
    hotkey_platform: str | None = None,
) -> CombatEngine:
    """Build only the disconnected engine available without application ownership."""

    if _live_intent(
        build_profile,
        measure_target_lock_timing_once_requested=False,
        monitor_target_lock_requested=False,
        dry_run_basic_attack_requested=False,
        controlled_basic_attack_once_requested=False,
        basic_attack_assist_requested=False,
        verify_read_path_requested=verify_read_path_requested,
        observe_active_slot_requested=observe_active_slot_requested,
        observe_target_lock_requested=observe_target_lock_requested,
        verify_active_combo_component_requested=(
            verify_active_combo_component_requested
        ),
        observe_combo_signal_candidates_requested=(
            observe_combo_signal_candidates_requested
        ),
        observe_inactive_combo_signal_candidates_requested=(
            observe_inactive_combo_signal_candidates_requested
        ),
        arm_inactive_combo_signal_candidates_requested=(
            arm_inactive_combo_signal_candidates_requested
        ),
        global_observation_hotkey_requested=global_observation_hotkey_requested,
        match_combo_correlation_requested=match_combo_correlation_requested,
    ):
        raise RuntimeError(
            "Live diagnostics require the private application resource owner."
        )
    return CombatEngine(
        memory_service=BuildValidationMemoryService(),
        input_service=DisabledInputService(),
    )


def _build_live_engine(
    owner: "_LiveApplicationResources | None",
    metadata: _ValidatedLiveMetadata | None,
    cleanup: _ProvisionalCleanup | None,
    build_profile: Path | None = None,
    *,
    verify_read_path_requested: bool = False,
    observation_profile: Path | None = None,
    observe_active_slot_requested: bool = False,
    target_observation_profile: Path | None = None,
    observe_target_lock_requested: bool = False,
    combo_verifier_profile: Path | None = None,
    verify_active_combo_component_requested: bool = False,
    combo_signal_candidate_profile: Path | None = None,
    observe_combo_signal_candidates_requested: bool = False,
    combo_correlation_profile: Path | None = None,
    match_combo_correlation_requested: bool = False,
    inactive_party_slot: int | None = None,
    observe_inactive_combo_signal_candidates_requested: bool = False,
    arm_inactive_combo_signal_candidates_requested: bool = False,
    global_observation_hotkey_requested: bool = False,
    locator: ExecutableLocator | None = None,
    handle_backend: ReadOnlyHandleBackend | None = None,
    reader_factory: Callable[[BuildValidationSession], MemoryReader] = (
        ValidatedProcessMemoryReader
    ),
    timer_factory: TimerFactory | None = None,
    clock: Clock = monotonic_clock,
    foreground_service: ForegroundIdentityService | None = None,
    cue_service: AudibleCueService | None = None,
    native_event_application: NativeEventApplication | None = None,
    hotkey_registrar: HotkeyRegistrar | None = None,
    hotkey_platform: str | None = None,
) -> CombatEngine:
    if (
        owner is None
        or type(owner) is not _LiveApplicationResources
        or metadata is None
        or cleanup is None
        or not owner._authorizes_live_build()
    ):
        raise RuntimeError("A claimed application owner is required.")
    correlation_profile = metadata.correlation_profile
    correlation_profile_invalid = False
    correlation_request_invalid = match_combo_correlation_requested and (
        combo_correlation_profile is None
        or correlation_profile_invalid
        or (
            observe_combo_signal_candidates_requested
            == observe_inactive_combo_signal_candidates_requested
        )
    )
    combo_request_conflict = (
        verify_active_combo_component_requested
        and (
            correlation_request_invalid
            or observe_active_slot_requested
            or observe_target_lock_requested
            or observe_combo_signal_candidates_requested
            or observe_inactive_combo_signal_candidates_requested
            or arm_inactive_combo_signal_candidates_requested
        )
    )
    candidate_request_conflict = (
        observe_combo_signal_candidates_requested
        and (
            correlation_request_invalid
            or observe_active_slot_requested
            or observe_target_lock_requested
            or verify_active_combo_component_requested
            or observe_inactive_combo_signal_candidates_requested
            or arm_inactive_combo_signal_candidates_requested
        )
    )
    inactive_candidate_request_conflict = (
        observe_inactive_combo_signal_candidates_requested
        and (
            correlation_request_invalid
            or observe_active_slot_requested
            or observe_target_lock_requested
            or verify_active_combo_component_requested
            or observe_combo_signal_candidates_requested
            or arm_inactive_combo_signal_candidates_requested
        )
    )
    armed_request_conflict = (
        arm_inactive_combo_signal_candidates_requested
        and (
            match_combo_correlation_requested
            or combo_correlation_profile is not None
            or observe_active_slot_requested
            or observe_target_lock_requested
            or verify_active_combo_component_requested
            or observe_combo_signal_candidates_requested
            or observe_inactive_combo_signal_candidates_requested
        )
    )
    armed_coordinator: ArmedInactiveComboCoordinator | None = None
    if arm_inactive_combo_signal_candidates_requested:
        raw_timer_factory = timer_factory or (
            lambda callback: QtSingleShotTimer(callback)
        )
        timer_cleanup: Callable[[], bool] | None = None

        def effective_timer_factory(callback: Callable[[], None]) -> object:
            nonlocal timer_cleanup
            timer = raw_timer_factory(callback)
            stopped = False

            def stop_timer() -> bool:
                nonlocal stopped
                if stopped:
                    return True
                stopped = True
                try:
                    timer.stop()
                except Exception:
                    return False
                return True

            timer_cleanup = cleanup.push(stop_timer)
            return timer

        armed_coordinator = ArmedInactiveComboCoordinator(
            timer_factory=effective_timer_factory,
            clock=clock,
            foreground_service=(
                foreground_service or WindowsForegroundIdentityService()
            ),
            cue_service=cue_service or WindowsAudibleCueService(),
            reader_factory=reader_factory,
            global_hotkey_mode=global_observation_hotkey_requested,
        )
        cleanup.push(armed_coordinator.close)
        if timer_cleanup is not None:
            cleanup.remove(timer_cleanup)
        if armed_request_conflict or not verify_read_path_requested:
            armed_coordinator.refuse_prerequisites()
        else:
            try:
                if locator is None and handle_backend is None:
                    locator, handle_backend = create_windows_backends()
                elif locator is None or handle_backend is None:
                    raise ValueError("Both live-validation dependencies are required.")
                armed_coordinator.prepare(
                    build_profile_path=build_profile,
                    active_profile_path=observation_profile,
                    combo_profile_path=combo_verifier_profile,
                    signal_profile_path=combo_signal_candidate_profile,
                    inactive_party_slot=inactive_party_slot,
                    locator=locator,
                    handle_backend=handle_backend,
                )
            except Exception:
                armed_coordinator.setup_error()
    session: BuildValidationSession | None = None
    if armed_coordinator is not None:
        session = armed_coordinator.session
    elif build_profile is not None:
        try:
            if locator is None and handle_backend is None:
                locator, handle_backend = create_windows_backends()
            elif locator is None or handle_backend is None:
                raise ValueError("Both live-validation dependencies are required.")
            session = validate_build(build_profile, locator, handle_backend)
        except UnsupportedOperatingSystemError as exc:
            session = BuildValidationSession(BuildValidationResult(
                state=BuildValidationState.REFUSED,
                reason=ValidationReason.UNSUPPORTED_OS,
                detail=str(exc),
            ))
        except Exception as exc:
            session = BuildValidationSession(BuildValidationResult(
                state=BuildValidationState.ERROR,
                reason=ValidationReason.UNEXPECTED_FAILURE,
                detail=f"Live validation setup failed: {exc}",
            ))
    if session is not None and armed_coordinator is None:
        session_cleanup_done = False

        def close_session() -> bool:
            nonlocal session_cleanup_done
            if session_cleanup_done:
                return True
            session_cleanup_done = True
            try:
                session.close()
            except Exception:
                return False
            return True

        cleanup.push(close_session)
    correlation_build_mismatch = (
        match_combo_correlation_requested
        and correlation_profile is not None
        and session is not None
        and session.result.executable_sha256 is not None
        and session.result.executable_sha256
        != correlation_profile.executable_sha256
    )
    if correlation_build_mismatch:
        candidate_request_conflict = candidate_request_conflict or (
            observe_combo_signal_candidates_requested
        )
        inactive_candidate_request_conflict = (
            inactive_candidate_request_conflict
            or observe_inactive_combo_signal_candidates_requested
        )
    verification = ReadPathVerificationResult.not_requested()
    if (
        verify_read_path_requested
        and not arm_inactive_combo_signal_candidates_requested
        and not correlation_request_invalid
        and not correlation_build_mismatch
    ):
        if build_profile is None or session is None:
            verification = ReadPathVerificationResult.profile_required()
        else:
            verification = verify_read_path(session, reader_factory)
    observation = ActiveSlotObservationResult.not_requested()
    target_observation = TargetLockObservationResult.not_requested()
    combo_verification = ComboVerifierResult.not_requested()
    combo_signal_candidates = ComboSignalCandidateResult.not_requested()
    inactive_combo_signal_candidates = InactiveComboSignalCandidateResult.not_requested()
    combo_correlation = ComboCorrelationResult.not_requested()
    active_profile = metadata.active_profile
    if (
        observe_active_slot_requested
        or observe_target_lock_requested
        or verify_active_combo_component_requested
        or observe_combo_signal_candidates_requested
        or observe_inactive_combo_signal_candidates_requested
    ):
        if observation_profile is None:
            if observe_active_slot_requested:
                observation = ActiveSlotObservationResult.refused(
                    "An active-slot observation profile is required."
                )
            if observe_target_lock_requested:
                target_observation = TargetLockObservationResult.refused(
                    "An active-slot observation profile is required."
                )
            if verify_active_combo_component_requested:
                combo_verification = ComboVerifierResult.refused_prerequisite()
            if observe_combo_signal_candidates_requested:
                combo_signal_candidates = ComboSignalCandidateResult.refused_prerequisite()
            if observe_inactive_combo_signal_candidates_requested:
                inactive_combo_signal_candidates = (
                    InactiveComboSignalCandidateResult.refused_prerequisite()
                )
    if (
        observe_active_slot_requested
        and active_profile is not None
        and not correlation_request_invalid
        and not candidate_request_conflict
        and not inactive_candidate_request_conflict
    ):
        if session is None:
            observation = ActiveSlotObservationResult.refused(
                "Exact build validation is required."
            )
        else:
            observation = observe_active_slot(
                session,
                verification,
                active_profile,
                reader_factory,
            )
    if (
        observe_target_lock_requested
        and active_profile is not None
        and not correlation_request_invalid
        and not candidate_request_conflict
        and not inactive_candidate_request_conflict
    ):
        if target_observation_profile is None:
            target_observation = TargetLockObservationResult.refused(
                "A target-observation profile is required."
            )
        elif session is None:
            target_observation = TargetLockObservationResult.refused(
                "Exact build validation is required."
            )
        else:
            assert metadata.target_profile is not None
            target_observation = observe_target_lock(
                session,
                verification,
                active_profile,
                metadata.target_profile,
                reader_factory,
            )
    if combo_request_conflict:
        combo_verification = ComboVerifierResult.refused_prerequisite()
    elif verify_active_combo_component_requested and active_profile is not None:
        if combo_verifier_profile is None or session is None:
            combo_verification = ComboVerifierResult.refused_prerequisite()
        else:
            assert metadata.combo_profile is not None
            combo_verification = verify_active_combo_component(
                session,
                verification,
                active_profile,
                metadata.combo_profile,
                reader_factory,
            )
    if candidate_request_conflict:
        combo_signal_candidates = ComboSignalCandidateResult.refused_prerequisite()
    elif observe_combo_signal_candidates_requested and active_profile is not None:
        if (
            combo_verifier_profile is None
            or combo_signal_candidate_profile is None
            or session is None
        ):
            combo_signal_candidates = ComboSignalCandidateResult.refused_prerequisite()
        else:
            assert metadata.combo_profile is not None
            assert metadata.signal_profile is not None
            combo_signal_candidates = observe_combo_signal_candidates(
                session,
                verification,
                active_profile,
                metadata.combo_profile,
                metadata.signal_profile,
                reader_factory,
            )
    if inactive_candidate_request_conflict:
        inactive_combo_signal_candidates = (
            InactiveComboSignalCandidateResult.refused_prerequisite()
        )
    elif (
        observe_inactive_combo_signal_candidates_requested
        and active_profile is not None
    ):
        if (
            combo_verifier_profile is None
            or combo_signal_candidate_profile is None
            or session is None
        ):
            inactive_combo_signal_candidates = (
                InactiveComboSignalCandidateResult.refused_prerequisite()
            )
        else:
            assert metadata.combo_profile is not None
            assert metadata.signal_profile is not None
            inactive_combo_signal_candidates = (
                observe_inactive_combo_signal_candidates(
                    session,
                    verification,
                    active_profile,
                    metadata.combo_profile,
                    metadata.signal_profile,
                    inactive_party_slot,
                    reader_factory,
                )
            )
    if match_combo_correlation_requested:
        if correlation_profile_invalid:
            combo_correlation = ComboCorrelationResult.refused(
                ComboCorrelationReason.PROFILE_INVALID
            )
        elif correlation_request_invalid or session is None:
            combo_correlation = ComboCorrelationResult.refused()
        elif (
            session.result.state is BuildValidationState.ERROR
            or verification.state is ReadPathVerificationState.ERROR
        ):
            combo_correlation = ComboCorrelationResult.error()
        else:
            assert correlation_profile is not None
            try:
                combo_correlation = match_combo_correlation(
                    session.result.executable_sha256,
                    correlation_profile,
                    active_candidates=combo_signal_candidates,
                    inactive_candidates=inactive_combo_signal_candidates,
                )
            except Exception:
                combo_correlation = ComboCorrelationResult.error()
        # The research-only mode publishes membership, never the observed pair.
        combo_signal_candidates = ComboSignalCandidateResult.not_requested()
        inactive_combo_signal_candidates = (
            InactiveComboSignalCandidateResult.not_requested()
        )
    engine = CombatEngine(
        memory_service=BuildValidationMemoryService(
            session,
            verification,
            observation,
            target_observation,
            combo_verification,
            combo_signal_candidates,
            inactive_combo_signal_candidates,
            armed_coordinator,
            combo_correlation,
        ),
        input_service=DisabledInputService(),
    )
    cleanup.push(engine.shutdown)
    if (
        global_observation_hotkey_requested
        and arm_inactive_combo_signal_candidates_requested
    ):
        application = native_event_application or QApplication.instance()
        if application is None:
            engine.global_hotkey_refused(error=True)
        else:
            try:
                controller = GlobalObservationHotkeyController(
                    application=application,
                    engine=engine,
                    registrar=(
                        hotkey_registrar
                        or WindowsGlobalHotkeyRegistrar(platform=hotkey_platform)
                    ),
                    request_quit=application.quit,
                )
                controller_cleanup = cleanup.push(controller.cleanup)
                engine.attach_global_hotkeys(controller)
                cleanup.remove(controller_cleanup)
            except Exception:
                raise RuntimeError("Global hotkey construction failed.")
    return engine


class _BasicAttackMaxActionsAction(argparse.Action):
    """Accept one canonical decimal lower bound for the production ceiling."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        option = option_string or self.dest
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option} may be specified only once")
        if (
            type(values) is not str
            or not values.isascii()
            or not values.isdecimal()
            or (len(values) > 1 and values.startswith("0"))
        ):
            parser.error(
                f"{option} must be one integer from 1 through "
                f"{BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING}"
            )
        parsed = int(values)
        if not 1 <= parsed <= BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING:
            parser.error(
                f"{option} must be one integer from 1 through "
                f"{BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING}"
            )
        setattr(namespace, self.dest, parsed)


class _BasicAttackIntervalAction(argparse.Action):
    """Accept one canonical decimal whole-millisecond assist interval."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        option = option_string or self.dest
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option} may be specified only once")
        if (
            type(values) is not str
            or not values.isascii()
            or not values.isdecimal()
            or (len(values) > 1 and values.startswith("0"))
        ):
            parser.error(
                f"{option} must be one integer from "
                f"{BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS} through "
                f"{BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS}"
            )
        parsed = int(values)
        if not (
            BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS
            <= parsed
            <= BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS
        ):
            parser.error(
                f"{option} must be one integer from "
                f"{BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS} through "
                f"{BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS}"
            )
        setattr(namespace, self.dest, parsed)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Start DragonSword Accessibility settings or diagnostics."
    )
    parser.add_argument(
        "--build-profile",
        type=Path,
        help="perform one read-only live validation using this metadata profile",
    )
    parser.add_argument(
        "--observation-profile",
        type=Path,
        help="build-specific active-slot metadata stored under profiles/user/",
    )
    parser.add_argument(
        "--observe-active-slot",
        action="store_true",
        help="perform one bounded read-only active-party-slot observation",
    )
    parser.add_argument(
        "--target-observation-profile",
        type=Path,
        help="build-specific target-lock metadata stored under profiles/user/",
    )
    parser.add_argument(
        "--observe-target-lock",
        action="store_true",
        help="perform one bounded read-only active-member target-lock observation",
    )
    parser.add_argument(
        "--measure-target-lock-timing-once",
        action="store_true",
        help="run one diagnostic-only measured P4 target-lock transaction",
    )
    parser.add_argument(
        "--monitor-target-lock",
        action="store_true",
        help="run the bounded read-only recurring target-lock monitor",
    )
    parser.add_argument(
        "--dry-run-basic-attack",
        action="store_true",
        help="run bounded BASIC_ATTACK proposals without any gameplay input",
    )
    parser.add_argument(
        "--controlled-basic-attack-once",
        action="store_true",
        help="allow at most one foreground BASIC_ATTACK left click",
    )
    parser.add_argument(
        "--basic-attack-assist",
        action="store_true",
        help="run bounded recurring foreground-only BASIC_ATTACK actions",
    )
    parser.add_argument(
        "--basic-attack-max-actions",
        action=_BasicAttackMaxActionsAction,
        default=None,
        metavar="COUNT",
        help=(
            "lower the BASIC_ATTACK assist F8-generation action ceiling "
            f"(1-{BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING}; default "
            f"{BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING})"
        ),
    )
    parser.add_argument(
        "--basic-attack-interval-ms",
        action=_BasicAttackIntervalAction,
        default=None,
        metavar="INTERVAL",
        help=(
            "set the BASIC_ATTACK assist completion-based interval in milliseconds "
            f"({BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS}-"
            f"{BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS}; default "
            f"{BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS})"
        ),
    )
    parser.add_argument(
        "--keyboard-layout",
        choices=tuple(layout.value for layout in KeyboardLayout),
        help="explicit logical action-binding preset for controlled input",
    )
    parser.add_argument(
        "--timing-target-state",
        choices=("absent", "present"),
        help="operator-declared prepared target state for the one-shot timing mode",
    )
    parser.add_argument(
        "--combo-verifier-profile",
        type=Path,
        help="candidate exact-build combo/FName metadata under profiles/user/",
    )
    parser.add_argument(
        "--verify-active-combo-component",
        action="store_true",
        help="perform one bounded active combo-component prerequisite verification",
    )
    parser.add_argument(
        "--combo-signal-candidate-profile",
        type=Path,
        help="exact-build adjacent candidate offsets stored under profiles/user/",
    )
    parser.add_argument(
        "--observe-combo-signal-candidates",
        action="store_true",
        help="perform one bounded observation of two uninterpreted signed candidates",
    )
    parser.add_argument(
        "--observe-inactive-combo-signal-candidates",
        action="store_true",
        help="observe candidates on one explicitly selected inactive party slot",
    )
    parser.add_argument(
        "--combo-correlation-profile",
        type=Path,
        help="exact-build historical pair catalog stored under profiles/user/",
    )
    parser.add_argument(
        "--match-combo-correlation",
        action="store_true",
        help="report only categorical catalog membership for one stable pair",
    )
    parser.add_argument(
        "--arm-inactive-combo-signal-candidates",
        action="store_true",
        help=(
            "prevalidate once, then arm one foreground-gated inactive-slot "
            "candidate observation"
        ),
    )
    parser.add_argument(
        "--global-observation-hotkey",
        action="store_true",
        help=(
            "replace local Arm with one global F7 request after global F9/F10 "
            "safety registration"
        ),
    )
    parser.add_argument(
        "--inactive-party-slot",
        action="append",
        type=int,
        choices=(1, 2, 3),
        help="select exactly one inactive party slot for this one-shot observation",
    )
    parser.add_argument(
        "--verify-read-path",
        action="store_true",
        help=(
            "after exact build validation, perform one two-byte PE signature read"
        ),
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="start offscreen, render one event cycle, then exit",
    )
    args = parser.parse_args(argv)
    if args.basic_attack_max_actions is not None and not args.basic_attack_assist:
        parser.error("--basic-attack-max-actions requires --basic-attack-assist")
    if args.basic_attack_interval_ms is not None and not args.basic_attack_assist:
        parser.error("--basic-attack-interval-ms requires --basic-attack-assist")
    if args.basic_attack_max_actions is None:
        args.basic_attack_max_actions = (
            BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING
        )
    if args.basic_attack_interval_ms is None:
        args.basic_attack_interval_ms = BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS
    if args.monitor_target_lock:
        required = (
            (args.build_profile, "--build-profile"),
            (args.verify_read_path, "--verify-read-path"),
            (args.observation_profile, "--observation-profile"),
            (args.target_observation_profile, "--target-observation-profile"),
        )
        missing = [name for value, name in required if not value]
        if missing:
            parser.error("--monitor-target-lock requires " + ", ".join(missing))
        conflicting_flags = (
            args.measure_target_lock_timing_once,
            args.observe_active_slot,
            args.observe_target_lock,
            args.verify_active_combo_component,
            args.observe_combo_signal_candidates,
            args.observe_inactive_combo_signal_candidates,
            args.match_combo_correlation,
            args.arm_inactive_combo_signal_candidates,
            args.global_observation_hotkey,
            args.smoke_test,
            args.dry_run_basic_attack,
            args.controlled_basic_attack_once,
            args.basic_attack_assist,
        )
        conflicting_metadata = (
            args.timing_target_state,
            args.combo_verifier_profile,
            args.combo_signal_candidate_profile,
            args.combo_correlation_profile,
            args.inactive_party_slot,
            args.keyboard_layout,
        )
        if any(conflicting_flags) or any(
            value is not None for value in conflicting_metadata
        ):
            parser.error(
                "--monitor-target-lock cannot be combined with another "
                "application or diagnostic mode"
            )
    if args.dry_run_basic_attack:
        required = (
            (args.build_profile, "--build-profile"),
            (args.verify_read_path, "--verify-read-path"),
            (args.observation_profile, "--observation-profile"),
            (args.target_observation_profile, "--target-observation-profile"),
        )
        missing = [name for value, name in required if not value]
        if missing:
            parser.error("--dry-run-basic-attack requires " + ", ".join(missing))
        conflicting_flags = (
            args.measure_target_lock_timing_once,
            args.monitor_target_lock,
            args.observe_active_slot,
            args.observe_target_lock,
            args.verify_active_combo_component,
            args.observe_combo_signal_candidates,
            args.observe_inactive_combo_signal_candidates,
            args.match_combo_correlation,
            args.arm_inactive_combo_signal_candidates,
            args.global_observation_hotkey,
            args.smoke_test,
            args.controlled_basic_attack_once,
            args.basic_attack_assist,
        )
        conflicting_metadata = (
            args.timing_target_state,
            args.combo_verifier_profile,
            args.combo_signal_candidate_profile,
            args.combo_correlation_profile,
            args.inactive_party_slot,
            args.keyboard_layout,
        )
        if any(conflicting_flags) or any(
            value is not None for value in conflicting_metadata
        ):
            parser.error(
                "--dry-run-basic-attack cannot be combined with another "
                "application or diagnostic mode"
            )
    if args.controlled_basic_attack_once:
        required = (
            (args.build_profile, "--build-profile"),
            (args.verify_read_path, "--verify-read-path"),
            (args.observation_profile, "--observation-profile"),
            (args.target_observation_profile, "--target-observation-profile"),
            (args.keyboard_layout, "--keyboard-layout"),
        )
        missing = [name for value, name in required if not value]
        if missing:
            parser.error(
                "--controlled-basic-attack-once requires " + ", ".join(missing)
            )
        conflicting_flags = (
            args.measure_target_lock_timing_once,
            args.monitor_target_lock,
            args.dry_run_basic_attack,
            args.basic_attack_assist,
            args.observe_active_slot,
            args.observe_target_lock,
            args.verify_active_combo_component,
            args.observe_combo_signal_candidates,
            args.observe_inactive_combo_signal_candidates,
            args.match_combo_correlation,
            args.arm_inactive_combo_signal_candidates,
            args.global_observation_hotkey,
            args.smoke_test,
        )
        conflicting_metadata = (
            args.timing_target_state,
            args.combo_verifier_profile,
            args.combo_signal_candidate_profile,
            args.combo_correlation_profile,
            args.inactive_party_slot,
        )
        if any(conflicting_flags) or any(
            value is not None for value in conflicting_metadata
        ):
            parser.error(
                "--controlled-basic-attack-once cannot be combined with another "
                "application or diagnostic mode"
            )
    if args.basic_attack_assist:
        required = (
            (args.build_profile, "--build-profile"),
            (args.verify_read_path, "--verify-read-path"),
            (args.observation_profile, "--observation-profile"),
            (args.target_observation_profile, "--target-observation-profile"),
            (args.keyboard_layout, "--keyboard-layout"),
        )
        missing = [name for value, name in required if not value]
        if missing:
            parser.error("--basic-attack-assist requires " + ", ".join(missing))
        conflicting_flags = (
            args.measure_target_lock_timing_once,
            args.monitor_target_lock,
            args.dry_run_basic_attack,
            args.controlled_basic_attack_once,
            args.observe_active_slot,
            args.observe_target_lock,
            args.verify_active_combo_component,
            args.observe_combo_signal_candidates,
            args.observe_inactive_combo_signal_candidates,
            args.match_combo_correlation,
            args.arm_inactive_combo_signal_candidates,
            args.global_observation_hotkey,
            args.smoke_test,
        )
        conflicting_metadata = (
            args.timing_target_state,
            args.combo_verifier_profile,
            args.combo_signal_candidate_profile,
            args.combo_correlation_profile,
            args.inactive_party_slot,
        )
        if any(conflicting_flags) or any(
            value is not None for value in conflicting_metadata
        ):
            parser.error(
                "--basic-attack-assist cannot be combined with another "
                "application or diagnostic mode"
            )
    if args.measure_target_lock_timing_once:
        if args.timing_target_state is None:
            parser.error(
                "--measure-target-lock-timing-once requires --timing-target-state"
            )
        required = (
            (args.build_profile, "--build-profile"),
            (args.verify_read_path, "--verify-read-path"),
            (args.observation_profile, "--observation-profile"),
            (args.target_observation_profile, "--target-observation-profile"),
        )
        missing = [name for value, name in required if not value]
        if missing:
            parser.error(
                "--measure-target-lock-timing-once requires " + ", ".join(missing)
            )
        conflicting_flags = (
            args.observe_active_slot,
            args.observe_target_lock,
            args.verify_active_combo_component,
            args.observe_combo_signal_candidates,
            args.observe_inactive_combo_signal_candidates,
            args.match_combo_correlation,
            args.arm_inactive_combo_signal_candidates,
            args.global_observation_hotkey,
            args.smoke_test,
            args.monitor_target_lock,
            args.dry_run_basic_attack,
            args.controlled_basic_attack_once,
            args.basic_attack_assist,
        )
        conflicting_metadata = (
            args.combo_verifier_profile,
            args.combo_signal_candidate_profile,
            args.combo_correlation_profile,
            args.inactive_party_slot,
            args.keyboard_layout,
        )
        if any(conflicting_flags) or any(
            value is not None for value in conflicting_metadata
        ):
            parser.error(
                "--measure-target-lock-timing-once cannot be combined with "
                "another application or diagnostic mode"
            )
    elif args.timing_target_state is not None:
        parser.error(
            "--timing-target-state requires --measure-target-lock-timing-once"
        )
    if args.keyboard_layout is not None and not (
        args.controlled_basic_attack_once or args.basic_attack_assist
    ):
        parser.error(
            "--keyboard-layout requires --controlled-basic-attack-once or "
            "--basic-attack-assist"
        )
    if args.verify_read_path and args.build_profile is None:
        parser.error("--verify-read-path requires --build-profile")
    if args.observe_active_slot and args.build_profile is None:
        parser.error("--observe-active-slot requires --build-profile")
    if args.observe_active_slot and not args.verify_read_path:
        parser.error("--observe-active-slot requires --verify-read-path")
    if args.observe_active_slot and args.observation_profile is None:
        parser.error("--observe-active-slot requires --observation-profile")
    if args.observe_target_lock and args.build_profile is None:
        parser.error("--observe-target-lock requires --build-profile")
    if args.observe_target_lock and not args.verify_read_path:
        parser.error("--observe-target-lock requires --verify-read-path")
    if args.observe_target_lock and args.observation_profile is None:
        parser.error("--observe-target-lock requires --observation-profile")
    if args.observe_target_lock and args.target_observation_profile is None:
        parser.error("--observe-target-lock requires --target-observation-profile")
    if args.verify_active_combo_component and args.build_profile is None:
        parser.error("--verify-active-combo-component requires --build-profile")
    if args.verify_active_combo_component and not args.verify_read_path:
        parser.error("--verify-active-combo-component requires --verify-read-path")
    if args.verify_active_combo_component and args.observation_profile is None:
        parser.error(
            "--verify-active-combo-component requires --observation-profile"
        )
    if args.verify_active_combo_component and args.combo_verifier_profile is None:
        parser.error(
            "--verify-active-combo-component requires --combo-verifier-profile"
        )
    if args.verify_active_combo_component and (
        args.observe_active_slot
        or args.observe_target_lock
        or args.observe_combo_signal_candidates
        or args.observe_inactive_combo_signal_candidates
    ):
        parser.error(
            "--verify-active-combo-component cannot be combined with observation flags"
        )
    if args.observe_combo_signal_candidates and args.build_profile is None:
        parser.error("--observe-combo-signal-candidates requires --build-profile")
    if args.observe_combo_signal_candidates and not args.verify_read_path:
        parser.error("--observe-combo-signal-candidates requires --verify-read-path")
    if args.observe_combo_signal_candidates and args.observation_profile is None:
        parser.error("--observe-combo-signal-candidates requires --observation-profile")
    if args.observe_combo_signal_candidates and args.combo_verifier_profile is None:
        parser.error("--observe-combo-signal-candidates requires --combo-verifier-profile")
    if (
        args.observe_combo_signal_candidates
        and args.combo_signal_candidate_profile is None
    ):
        parser.error(
            "--observe-combo-signal-candidates requires "
            "--combo-signal-candidate-profile"
        )
    if args.observe_combo_signal_candidates and (
        args.observe_active_slot
        or args.observe_target_lock
        or args.verify_active_combo_component
        or args.observe_inactive_combo_signal_candidates
    ):
        parser.error(
            "--observe-combo-signal-candidates cannot be combined with other "
            "observation or verifier modes"
        )
    if args.observe_inactive_combo_signal_candidates and args.build_profile is None:
        parser.error(
            "--observe-inactive-combo-signal-candidates requires --build-profile"
        )
    if args.observe_inactive_combo_signal_candidates and not args.verify_read_path:
        parser.error(
            "--observe-inactive-combo-signal-candidates requires --verify-read-path"
        )
    if (
        args.observe_inactive_combo_signal_candidates
        and args.observation_profile is None
    ):
        parser.error(
            "--observe-inactive-combo-signal-candidates requires --observation-profile"
        )
    if (
        args.observe_inactive_combo_signal_candidates
        and args.combo_verifier_profile is None
    ):
        parser.error(
            "--observe-inactive-combo-signal-candidates requires "
            "--combo-verifier-profile"
        )
    if (
        args.observe_inactive_combo_signal_candidates
        and args.combo_signal_candidate_profile is None
    ):
        parser.error(
            "--observe-inactive-combo-signal-candidates requires "
            "--combo-signal-candidate-profile"
        )
    if args.observe_inactive_combo_signal_candidates and (
        args.inactive_party_slot is None or len(args.inactive_party_slot) != 1
    ):
        parser.error(
            "--observe-inactive-combo-signal-candidates requires exactly one "
            "--inactive-party-slot"
        )
    if args.observe_inactive_combo_signal_candidates and (
        args.observe_active_slot
        or args.observe_target_lock
        or args.verify_active_combo_component
        or args.observe_combo_signal_candidates
    ):
        parser.error(
            "--observe-inactive-combo-signal-candidates cannot be combined with "
            "other observation or verifier modes"
        )
    if args.match_combo_correlation and args.combo_correlation_profile is None:
        parser.error(
            "--match-combo-correlation requires --combo-correlation-profile"
        )
    if args.match_combo_correlation and (
        args.observe_combo_signal_candidates
        == args.observe_inactive_combo_signal_candidates
    ):
        parser.error(
            "--match-combo-correlation requires exactly one immediate combo "
            "candidate observation mode"
        )
    if (
        args.combo_correlation_profile is not None
        and not args.match_combo_correlation
    ):
        parser.error(
            "--combo-correlation-profile requires --match-combo-correlation"
        )
    if args.match_combo_correlation and args.smoke_test:
        parser.error(
            "--match-combo-correlation cannot be combined with --smoke-test"
        )
    if args.arm_inactive_combo_signal_candidates and args.build_profile is None:
        parser.error(
            "--arm-inactive-combo-signal-candidates requires --build-profile"
        )
    if args.arm_inactive_combo_signal_candidates and not args.verify_read_path:
        parser.error(
            "--arm-inactive-combo-signal-candidates requires --verify-read-path"
        )
    if (
        args.arm_inactive_combo_signal_candidates
        and args.observation_profile is None
    ):
        parser.error(
            "--arm-inactive-combo-signal-candidates requires --observation-profile"
        )
    if (
        args.arm_inactive_combo_signal_candidates
        and args.combo_verifier_profile is None
    ):
        parser.error(
            "--arm-inactive-combo-signal-candidates requires "
            "--combo-verifier-profile"
        )
    if (
        args.arm_inactive_combo_signal_candidates
        and args.combo_signal_candidate_profile is None
    ):
        parser.error(
            "--arm-inactive-combo-signal-candidates requires "
            "--combo-signal-candidate-profile"
        )
    if args.arm_inactive_combo_signal_candidates and (
        args.inactive_party_slot is None or len(args.inactive_party_slot) != 1
    ):
        parser.error(
            "--arm-inactive-combo-signal-candidates requires exactly one "
            "--inactive-party-slot"
        )
    if args.arm_inactive_combo_signal_candidates and (
        args.observe_active_slot
        or args.observe_target_lock
        or args.verify_active_combo_component
        or args.observe_combo_signal_candidates
        or args.observe_inactive_combo_signal_candidates
    ):
        parser.error(
            "--arm-inactive-combo-signal-candidates cannot be combined with "
            "other observation or verifier modes"
        )
    if args.arm_inactive_combo_signal_candidates and args.smoke_test:
        parser.error(
            "--arm-inactive-combo-signal-candidates cannot be combined with "
            "--smoke-test"
        )
    if (
        args.global_observation_hotkey
        and not args.arm_inactive_combo_signal_candidates
    ):
        parser.error(
            "--global-observation-hotkey requires "
            "--arm-inactive-combo-signal-candidates"
        )
    if (
        args.observation_profile is not None
        and not args.observe_active_slot
        and not args.observe_target_lock
        and not args.verify_active_combo_component
        and not args.observe_combo_signal_candidates
        and not args.observe_inactive_combo_signal_candidates
        and not args.arm_inactive_combo_signal_candidates
        and not args.measure_target_lock_timing_once
        and not args.monitor_target_lock
        and not args.dry_run_basic_attack
        and not args.controlled_basic_attack_once
        and not args.basic_attack_assist
    ):
        parser.error(
            "--observation-profile requires --observe-active-slot or "
            "--observe-target-lock"
        )
    if (
        args.target_observation_profile is not None
        and not args.observe_target_lock
        and not args.measure_target_lock_timing_once
        and not args.monitor_target_lock
        and not args.dry_run_basic_attack
        and not args.controlled_basic_attack_once
        and not args.basic_attack_assist
    ):
        parser.error(
            "--target-observation-profile requires --observe-target-lock"
        )
    if (
        args.combo_verifier_profile is not None
        and not args.verify_active_combo_component
        and not args.observe_combo_signal_candidates
        and not args.observe_inactive_combo_signal_candidates
        and not args.arm_inactive_combo_signal_candidates
    ):
        parser.error(
            "--combo-verifier-profile requires --verify-active-combo-component or "
            "--observe-combo-signal-candidates"
        )
    if (
        args.combo_signal_candidate_profile is not None
        and not args.observe_combo_signal_candidates
        and not args.observe_inactive_combo_signal_candidates
        and not args.arm_inactive_combo_signal_candidates
    ):
        parser.error(
            "--combo-signal-candidate-profile requires "
            "--observe-combo-signal-candidates"
        )
    if args.inactive_party_slot is not None:
        if (
            not args.observe_inactive_combo_signal_candidates
            and not args.arm_inactive_combo_signal_candidates
        ):
            parser.error(
                "--inactive-party-slot requires "
                "an inactive-slot observation mode"
            )
        args.inactive_party_slot = args.inactive_party_slot[0]
    return args


_DIAGNOSTIC_ARGUMENTS = (
    "build_profile",
    "verify_read_path",
    "observation_profile",
    "observe_active_slot",
    "target_observation_profile",
    "observe_target_lock",
    "measure_target_lock_timing_once",
    "monitor_target_lock",
    "dry_run_basic_attack",
    "controlled_basic_attack_once",
    "basic_attack_assist",
    "keyboard_layout",
    "timing_target_state",
    "combo_verifier_profile",
    "verify_active_combo_component",
    "combo_signal_candidate_profile",
    "observe_combo_signal_candidates",
    "combo_correlation_profile",
    "match_combo_correlation",
    "inactive_party_slot",
    "observe_inactive_combo_signal_candidates",
    "arm_inactive_combo_signal_candidates",
    "global_observation_hotkey",
)


def requests_diagnostic_interface(args: argparse.Namespace) -> bool:
    """Return whether validated parsed arguments request diagnostics."""
    return any(getattr(args, name, None) for name in _DIAGNOSTIC_ARGUMENTS)


def _validate_live_metadata(args: argparse.Namespace) -> _ValidatedLiveMetadata:
    """Strictly load all local live metadata without protected activity."""

    timing_requested = getattr(args, "measure_target_lock_timing_once", False)
    monitor_requested = getattr(args, "monitor_target_lock", False)
    dry_run_requested = getattr(args, "dry_run_basic_attack", False)
    controlled_requested = getattr(args, "controlled_basic_attack_once", False)
    assist_requested = getattr(args, "basic_attack_assist", False)
    assist_action_limit = getattr(
        args,
        "basic_attack_max_actions",
        BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING,
    )
    assist_interval_ms = getattr(
        args,
        "basic_attack_interval_ms",
        BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS,
    )
    timing_state_raw = getattr(args, "timing_target_state", None)
    flag_names = (
        "verify_read_path",
        "observe_active_slot",
        "observe_target_lock",
        "verify_active_combo_component",
        "observe_combo_signal_candidates",
        "observe_inactive_combo_signal_candidates",
        "arm_inactive_combo_signal_candidates",
        "global_observation_hotkey",
        "match_combo_correlation",
        "smoke_test",
        "measure_target_lock_timing_once",
        "monitor_target_lock",
        "dry_run_basic_attack",
        "controlled_basic_attack_once",
        "basic_attack_assist",
    )
    if any(type(getattr(args, name, False)) is not bool for name in flag_names):
        raise ValueError("Malformed live request.")
    if (
        type(assist_action_limit) is not int
        or not 1
        <= assist_action_limit
        <= BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING
        or (
            not assist_requested
            and assist_action_limit
            != BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING
        )
    ):
        raise ValueError("BASIC_ATTACK assist action limit is invalid.")
    if (
        type(assist_interval_ms) is not int
        or not BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS
        <= assist_interval_ms
        <= BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS
        or (
            not assist_requested
            and assist_interval_ms != BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS
        )
    ):
        raise ValueError("BASIC_ATTACK assist interval is invalid.")
    keyboard_layout = getattr(args, "keyboard_layout", None)
    if controlled_requested or assist_requested:
        if type(keyboard_layout) is not str or keyboard_layout not in {
            layout.value for layout in KeyboardLayout
        }:
            raise ValueError("Controlled input keyboard layout is invalid.")
    elif keyboard_layout is not None:
        raise ValueError("Keyboard layout is not valid for this mode.")
    if timing_requested:
        if type(timing_state_raw) is not str or timing_state_raw not in {
            "absent",
            "present",
        }:
            raise ValueError("Timing state is invalid.")
        timing_state = timing_state_raw
    elif timing_state_raw is not None:
        raise ValueError("Timing state is not valid for this mode.")
    else:
        timing_state = None
    if args.build_profile is None:
        raise ValueError("A build profile is required.")

    observations = (
        args.observe_active_slot,
        args.observe_target_lock,
        args.verify_active_combo_component,
        args.observe_combo_signal_candidates,
        args.observe_inactive_combo_signal_candidates,
        args.arm_inactive_combo_signal_candidates,
        timing_requested,
        monitor_requested,
        dry_run_requested,
        controlled_requested,
        assist_requested,
    )
    if any(observations) and not args.verify_read_path:
        raise ValueError("Read-path verification is required.")
    if sum(bool(value) for value in observations) > 1:
        raise ValueError("Live diagnostic modes conflict.")
    if args.global_observation_hotkey and not args.arm_inactive_combo_signal_candidates:
        raise ValueError("Global observation requires the armed mode.")
    if args.match_combo_correlation and (
        args.observe_combo_signal_candidates
        == args.observe_inactive_combo_signal_candidates
    ):
        raise ValueError("Correlation requires exactly one candidate mode.")
    if args.match_combo_correlation and args.smoke_test:
        raise ValueError("Correlation and smoke mode conflict.")
    if args.arm_inactive_combo_signal_candidates and (
        args.match_combo_correlation or args.smoke_test
    ):
        raise ValueError("Armed mode conflicts with this request.")
    if timing_requested and (
        args.observe_active_slot
        or args.observe_target_lock
        or args.verify_active_combo_component
        or args.observe_combo_signal_candidates
        or args.observe_inactive_combo_signal_candidates
        or args.arm_inactive_combo_signal_candidates
        or args.global_observation_hotkey
        or args.match_combo_correlation
        or args.smoke_test
        or monitor_requested
    ):
        raise ValueError("Timing mode conflicts with this request.")

    active_required = any(observations)
    combo_required = any(
        (
            args.verify_active_combo_component,
            args.observe_combo_signal_candidates,
            args.observe_inactive_combo_signal_candidates,
            args.arm_inactive_combo_signal_candidates,
        )
    )
    signal_required = any(
        (
            args.observe_combo_signal_candidates,
            args.observe_inactive_combo_signal_candidates,
            args.arm_inactive_combo_signal_candidates,
        )
    )
    inactive_required = any(
        (
            args.observe_inactive_combo_signal_candidates,
            args.arm_inactive_combo_signal_candidates,
        )
    )
    required_paths = (
        (active_required, args.observation_profile),
        (
            args.observe_target_lock
            or timing_requested
            or monitor_requested
            or dry_run_requested
            or controlled_requested
            or assist_requested,
            args.target_observation_profile,
        ),
        (combo_required, args.combo_verifier_profile),
        (signal_required, args.combo_signal_candidate_profile),
        (args.match_combo_correlation, args.combo_correlation_profile),
    )
    if any(required and path is None for required, path in required_paths):
        raise ValueError("Required live metadata is unavailable.")
    permitted_paths = (
        (active_required, args.observation_profile),
        (
            args.observe_target_lock
            or timing_requested
            or monitor_requested
            or dry_run_requested
            or controlled_requested
            or assist_requested,
            args.target_observation_profile,
        ),
        (combo_required, args.combo_verifier_profile),
        (signal_required, args.combo_signal_candidate_profile),
        (args.match_combo_correlation, args.combo_correlation_profile),
    )
    if any(not permitted and path is not None for permitted, path in permitted_paths):
        raise ValueError("Live metadata is not valid for this mode.")
    if inactive_required:
        slot = args.inactive_party_slot
        if type(slot) is not int or slot not in (1, 2, 3):
            raise ValueError("One selected inactive slot is required.")
    elif args.inactive_party_slot is not None:
        raise ValueError("Inactive slot is not valid for this mode.")

    build = BuildProfile.load(args.build_profile)
    active = (
        ActiveSlotObservationProfile.load(args.observation_profile)
        if active_required
        else None
    )
    target = (
        TargetObservationProfile.load(args.target_observation_profile)
        if (
            args.observe_target_lock
            or timing_requested
            or monitor_requested
            or dry_run_requested
            or controlled_requested
            or assist_requested
        )
        else None
    )
    combo = (
        ComboVerifierProfile.load(args.combo_verifier_profile)
        if combo_required
        else None
    )
    signal = (
        ComboSignalCandidateProfile.load(args.combo_signal_candidate_profile)
        if signal_required
        else None
    )
    correlation = (
        ComboCorrelationProfile.load(args.combo_correlation_profile)
        if args.match_combo_correlation
        else None
    )
    declared_digests = [build.executable_sha256]
    declared_digests.extend(
        profile.build_executable_sha256
        for profile in (active, target, combo, signal)
        if profile is not None
    )
    if correlation is not None:
        declared_digests.append(correlation.executable_sha256)
    if len(set(declared_digests)) != 1:
        raise ValueError("Live metadata build declarations differ.")
    return _ValidatedLiveMetadata(
        build,
        active,
        target,
        combo,
        signal,
        correlation,
        args.inactive_party_slot,
        timing_state,
    )


def _default_live_engine_factory(
    owner: "_LiveApplicationResources",
    metadata: _ValidatedLiveMetadata,
    cleanup: _ProvisionalCleanup,
    args: argparse.Namespace,
    application: QApplication,
    dependencies: dict[str, object],
) -> CombatEngine:
    selected_dependencies = dict(dependencies)
    native_application = selected_dependencies.pop(
        "native_event_application", application
    )
    return _build_live_engine(
        owner,
        metadata,
        cleanup,
        args.build_profile,
        verify_read_path_requested=args.verify_read_path,
        observation_profile=args.observation_profile,
        observe_active_slot_requested=args.observe_active_slot,
        target_observation_profile=args.target_observation_profile,
        observe_target_lock_requested=args.observe_target_lock,
        combo_verifier_profile=args.combo_verifier_profile,
        verify_active_combo_component_requested=args.verify_active_combo_component,
        combo_signal_candidate_profile=args.combo_signal_candidate_profile,
        observe_combo_signal_candidates_requested=(
            args.observe_combo_signal_candidates
        ),
        combo_correlation_profile=args.combo_correlation_profile,
        match_combo_correlation_requested=args.match_combo_correlation,
        inactive_party_slot=args.inactive_party_slot,
        observe_inactive_combo_signal_candidates_requested=(
            args.observe_inactive_combo_signal_candidates
        ),
        arm_inactive_combo_signal_candidates_requested=(
            args.arm_inactive_combo_signal_candidates
        ),
        global_observation_hotkey_requested=args.global_observation_hotkey,
        native_event_application=native_application,
        **selected_dependencies,
    )


class _QtControlDispatcher(QObject):
    """Queue one callable onto the QApplication control thread without a timer."""

    requested = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.requested.connect(
            self._deliver,
            Qt.ConnectionType.QueuedConnection,
        )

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


def _default_target_lock_monitor_factory(
    owner: "_TargetLockMonitorApplicationResources",
    metadata: _ValidatedLiveMetadata,
    _application: QApplication,
    dependencies: dict[str, object],
) -> object:
    """Construct the explicit B2 runtime only for one claimed lease owner."""

    from dragonsword_accessibility.services.target_lock_monitor_runtime import (
        TargetLockMonitorRuntime,
    )

    if not owner._authorizes_monitor_build():
        raise RuntimeError("A claimed target-lock monitor owner is required.")
    if metadata.active_profile is None or metadata.target_profile is None:
        raise RuntimeError("Target-lock monitor metadata is incomplete.")
    selected = dict(dependencies)
    locator = selected.pop("locator", None)
    handle_backend = selected.pop("handle_backend", None)
    if locator is None and handle_backend is None:
        locator, handle_backend = create_windows_backends()
    elif locator is None or handle_backend is None:
        raise RuntimeError("Monitor validation dependencies are incomplete.")
    foreground_service = selected.pop("foreground_service", None)
    if foreground_service is None:
        foreground_service = WindowsForegroundIdentityService()
    controlled_input_service = selected.pop("controlled_input_service", None)
    if controlled_input_service is not None:
        if type(controlled_input_service) is not ControlledBasicAttackInputService:
            raise RuntimeError("Controlled input dependency is malformed.")
        controlled_input_service.configure_target(
            metadata.build_profile,
            locator,
            foreground_service,
        )
    kwargs: dict[str, object] = {
        "profile": metadata.build_profile,
        "active_profile": metadata.active_profile,
        "target_profile": metadata.target_profile,
        "locator": locator,
        "handle_backend": handle_backend,
        "foreground_service": foreground_service,
        "sink": owner.monitor_status_changed,
    }
    for name in (
        "reader_factory",
        "thread_factory",
        "monotonic_clock",
        "scheduler",
        "control_dispatcher",
        "worker_factory",
        "retain_status_history",
    ):
        if name in selected:
            kwargs[name] = selected.pop(name)
    if selected:
        raise RuntimeError("Unexpected target-lock monitor dependency.")
    return TargetLockMonitorRuntime(**kwargs)  # type: ignore[arg-type]


class _TargetLockMonitorApplicationResources:
    """Own one explicit P2/P3/B1/P4 recurring monitor lifecycle."""

    _NORMAL_STOP_REASONS = frozenset(
        {
            TargetLockMonitorReason.USER_STOP,
            TargetLockMonitorReason.EMERGENCY_STOP,
            TargetLockMonitorReason.QUIT,
            TargetLockMonitorReason.WINDOW_CLOSE,
            TargetLockMonitorReason.SHUTDOWN,
            TargetLockMonitorReason.SESSION_LIMIT_REACHED,
        }
    )

    def __init__(
        self,
        application: QApplication,
        args: argparse.Namespace,
        *,
        lease_backend_factory: Callable[[], object] = WindowsObservationLeaseBackend,
        lease_coordinator_factory: Callable[..., object] = ObservationLeaseCoordinator,
        monitor_factory: Callable[..., object] = _default_target_lock_monitor_factory,
        monitor_dependencies: dict[str, object] | None = None,
        dry_run_engine: CombatEngine | None = None,
        controlled_input_once: bool = False,
        status_sink: (
            Callable[[TargetLockMonitorStatus, TargetLockFact | None], None] | None
        ) = None,
    ) -> None:
        if type(controlled_input_once) is not bool:
            raise TypeError("controlled_input_once must be a bool")
        if controlled_input_once and dry_run_engine is None:
            raise ValueError("Controlled input requires the BASIC_ATTACK engine owner.")
        self._application = application
        self._control_thread = get_ident()
        self._coordinator: object | None = None
        self._generation: int | None = None
        self._monitor: object | None = None
        self._building = False
        self._started = False
        self._stop_attempted = False
        self._cleanup_acknowledged = False
        self._completed = False
        self._shutdown_result: bool | None = None
        self._message_emitted = False
        self._terminal_reason: TargetLockMonitorReason | None = None
        self._status: TargetLockMonitorStatus | None = None
        self._fact: TargetLockFact | None = None
        self._status_sink = status_sink
        self._dry_run_engine = dry_run_engine
        self._controlled_input_once = controlled_input_once
        self._dry_run_engine_cleanup: bool | None = None

        try:
            metadata = _validate_live_metadata(args)
        except Exception:
            self._fail_startup("metadata_refused")
        try:
            coordinator = lease_coordinator_factory(
                backend=lease_backend_factory(),
                sink=self._lease_status_changed,
            )
        except Exception:
            self._fail_startup("lease_acquire_error")
        self._coordinator = coordinator
        try:
            accepted = coordinator.request_acquire()
            status = coordinator.status
        except Exception:
            self._fail_startup("lease_acquire_error")
        if accepted is not True or not _LiveApplicationResources._acquired_status(status):
            try:
                coordinator.stop()
            except Exception:
                pass
            self._fail_startup("lease_acquire_refused")
        try:
            generation = coordinator.claim_protected_owner()
        except Exception:
            generation = None
        if type(generation) is not int or generation <= 0:
            try:
                coordinator.stop()
            except Exception:
                pass
            self._fail_startup("owner_claim_refused")
        self._generation = generation

        self._building = True
        try:
            selected_dependencies = dict(monitor_dependencies or {})
            if dry_run_engine is not None:
                selected_dependencies.setdefault("retain_status_history", False)
            hotkey_registrar = selected_dependencies.pop("hotkey_registrar", None)
            hotkey_platform = selected_dependencies.pop("hotkey_platform", None)
            native_event_application = selected_dependencies.pop(
                "native_event_application", application
            )
            monitor = monitor_factory(
                self,
                metadata,
                application,
                selected_dependencies,
            )
            if not all(
                callable(getattr(monitor, name, None))
                for name in ("start", "stop", "current_fact")
            ):
                raise RuntimeError("Target-lock monitor is malformed.")
            self._monitor = monitor
            if dry_run_engine is not None:
                from dragonsword_accessibility.services.basic_attack_dry_run import (
                    GlobalBasicAttackDryRunHotkeyController,
                )

                controller = GlobalBasicAttackDryRunHotkeyController(
                    application=native_event_application,
                    engine=dry_run_engine,
                    registrar=(
                        hotkey_registrar
                        or WindowsGlobalHotkeyRegistrar(platform=hotkey_platform)
                    ),
                    request_emergency_cleanup=self.emergency_stop,
                    request_quit_cleanup=self.quit,
                )
                dry_run_engine.attach_dry_run_hotkeys(controller)
                if self._controlled_input_once:
                    dry_run_engine.attach_controlled_input_failure_handler(
                        self.emergency_stop
                    )
        except Exception:
            self._building = False
            self._terminal_reason = TargetLockMonitorReason.WORKER_CREATION_FAILED
            self._begin_stop(self._terminal_reason)
        finally:
            self._building = False

    @property
    def status(self) -> TargetLockMonitorStatus | None:
        return self._status

    @property
    def current_fact(self) -> TargetLockFact | None:
        monitor = self._monitor
        if monitor is None:
            return None
        try:
            fact = monitor.current_fact()
        except Exception:
            return None
        return fact if type(fact) is TargetLockFact else None

    def _authorizes_monitor_build(self) -> bool:
        return (
            get_ident() == self._control_thread
            and self._building
            and type(self._generation) is int
            and self._generation > 0
            and not self._stop_attempted
            and self._shutdown_result is None
        )

    def start(self) -> bool:
        if (
            get_ident() != self._control_thread
            or self._started
            or self._completed
            or self._stop_attempted
            or self._monitor is None
            or type(self._generation) is not int
        ):
            return False
        self._started = True
        try:
            accepted = self._monitor.start(session_generation=self._generation)
        except Exception:
            accepted = False
        if accepted is not True and not self._stop_attempted:
            self._terminal_reason = TargetLockMonitorReason.WORKER_CREATION_FAILED
            self._begin_stop(self._terminal_reason)
        return accepted is True

    def emergency_stop(self) -> None:
        self._begin_stop(TargetLockMonitorReason.EMERGENCY_STOP)

    def quit(self) -> None:
        self._begin_stop(TargetLockMonitorReason.QUIT)

    def shutdown(self) -> bool:
        if get_ident() != self._control_thread:
            return False
        if self._shutdown_result is not None:
            return self._shutdown_result
        self._begin_stop(TargetLockMonitorReason.SHUTDOWN)
        return False

    def window_closed(self) -> None:
        self._begin_stop(TargetLockMonitorReason.WINDOW_CLOSE)

    def monitor_status_changed(
        self,
        status: TargetLockMonitorStatus,
        fact: TargetLockFact | None,
    ) -> None:
        if (
            get_ident() != self._control_thread
            or type(status) is not TargetLockMonitorStatus
            or (fact is not None and type(fact) is not TargetLockFact)
            or self._completed
        ):
            self._terminal_reason = TargetLockMonitorReason.DELIVERY_ERROR
            self._begin_stop(self._terminal_reason)
            return
        self._status = status
        self._fact = fact
        if self._dry_run_engine is not None:
            try:
                accepted = self._dry_run_engine.update_dry_run_target_lock(status, fact)
            except Exception:
                accepted = False
            if accepted is not True:
                self._terminal_reason = TargetLockMonitorReason.GENERATION_REPLACED
                self._begin_stop(self._terminal_reason)
                return
        if self._status_sink is not None:
            try:
                self._status_sink(status, fact)
            except Exception:
                self._terminal_reason = TargetLockMonitorReason.DELIVERY_ERROR
                self._begin_stop(self._terminal_reason)
                return
        if status.state is TargetLockMonitorState.STOPPING:
            self._terminal_reason = status.reason
            self._stop_lease_only()
        elif status.state is TargetLockMonitorState.STOPPED:
            self._terminal_reason = status.reason
            self._stop_lease_only()
            engine_cleanup = self._cleanup_dry_run_engine()
            self._acknowledge_cleanup(
                status.reason is not TargetLockMonitorReason.CLEANUP_ERROR
                and engine_cleanup
            )

    def _begin_stop(self, reason: TargetLockMonitorReason) -> None:
        if self._completed or self._stop_attempted:
            return
        self._terminal_reason = reason
        self._stop_lease_only()
        monitor = self._monitor
        if monitor is None or not self._started:
            self._acknowledge_cleanup(self._cleanup_dry_run_engine())
            return
        try:
            accepted = monitor.stop(reason)
        except Exception:
            accepted = False
        if accepted is not True:
            self._terminal_reason = TargetLockMonitorReason.CLEANUP_ERROR
            self._acknowledge_cleanup(False)

    def _stop_lease_only(self) -> None:
        if self._stop_attempted:
            return
        self._stop_attempted = True
        coordinator = self._coordinator
        try:
            accepted = coordinator.stop() if coordinator is not None else False
            status = coordinator.status if coordinator is not None else None
        except Exception:
            accepted = False
            status = None
        if accepted is not True or not _TargetLockTimingApplicationResources._stopping_owner_status(
            status
        ):
            self._finish(False, "lease_stop_error")

    def _acknowledge_cleanup(self, succeeded: bool) -> None:
        if self._completed or self._cleanup_acknowledged:
            return
        self._cleanup_acknowledged = True
        coordinator = self._coordinator
        generation = self._generation
        try:
            accepted = (
                coordinator.owner_cleanup_complete(generation, succeeded)
                if coordinator is not None and type(generation) is int
                else False
            )
        except Exception:
            accepted = False
        if accepted is not True:
            self._finish(False, "owner_cleanup_error")
            return
        self._inspect_release()

    def _lease_status_changed(self, _status: object) -> None:
        if (
            get_ident() == self._control_thread
            and self._cleanup_acknowledged
            and not self._completed
        ):
            self._inspect_release()

    def _inspect_release(self) -> None:
        coordinator = self._coordinator
        try:
            status = coordinator.status if coordinator is not None else None
        except Exception:
            status = None
        if _LiveApplicationResources._released_status(status):
            reason = self._terminal_reason
            self._finish(
                reason in self._NORMAL_STOP_REASONS,
                reason.value if type(reason) is TargetLockMonitorReason else "monitor_error",
            )
            return
        if (
            getattr(status, "state", None) is ObservationLeaseState.RELEASING
            and getattr(status, "reason", None)
            is ObservationLeaseReason.RELEASE_REQUESTED
            and getattr(status, "cleanup_pending", None) is True
        ):
            return
        self._finish(False, "lease_release_error")

    def _finish(self, succeeded: bool, reason: str) -> None:
        if self._completed:
            return
        self._completed = True
        self._shutdown_result = succeeded
        if not succeeded and not self._message_emitted:
            self._message_emitted = True
            print(
                json.dumps(
                    {"reason": reason, "status": "failed"},
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                file=sys.stderr,
            )
        self._application.quit()

    def _cleanup_dry_run_engine(self) -> bool:
        if self._dry_run_engine_cleanup is not None:
            return self._dry_run_engine_cleanup
        engine = self._dry_run_engine
        if engine is None:
            self._dry_run_engine_cleanup = True
            return True
        try:
            result = engine.shutdown() is True
        except Exception:
            result = False
        self._dry_run_engine_cleanup = result
        return result

    def _fail_startup(self, reason: str) -> None:
        self._finish(False, reason)
        raise _LiveApplicationError("Target-lock monitor startup failed.") from None


def _default_target_lock_timing_factory(
    owner: "_TargetLockTimingApplicationResources",
    metadata: _ValidatedLiveMetadata,
    _application: QApplication,
    dependencies: dict[str, object],
) -> object:
    """Construct P4 and native dependencies only for one claimed timing owner."""

    import time
    from threading import Thread

    from dragonsword_accessibility.memory.build_validation import (
        validate_loaded_profile,
    )
    from dragonsword_accessibility.services.target_lock_timing_measurement import (
        TargetLockTimingMeasurement,
        _ForegroundCheckOutcome,
        _ForegroundCheckResult,
        _IdentityCheckOutcome,
        _IdentityCheckResult,
        parse_prepared_target_state,
    )

    if not owner._authorizes_timing_build():
        raise RuntimeError("A claimed timing owner is required.")
    if (
        metadata.active_profile is None
        or metadata.target_profile is None
        or metadata.timing_target_state is None
    ):
        raise RuntimeError("Timing metadata is incomplete.")
    selected = dict(dependencies)
    locator = selected.pop("locator", None)
    handle_backend = selected.pop("handle_backend", None)
    if locator is None and handle_backend is None:
        locator, handle_backend = create_windows_backends()
    elif locator is None or handle_backend is None:
        raise RuntimeError("Timing validation dependencies are incomplete.")
    foreground_service = selected.pop("foreground_service", None)
    if foreground_service is None:
        foreground_service = WindowsForegroundIdentityService()
    reader_factory = selected.pop("reader_factory", ValidatedProcessMemoryReader)
    dispatcher = selected.pop("control_dispatcher", None)
    if dispatcher is None:
        dispatcher = _QtControlDispatcher()
    thread_factory = selected.pop(
        "thread_factory",
        lambda target: Thread(target=target, name="target-lock-timing-worker"),
    )
    clock = selected.pop("monotonic_clock", time.monotonic_ns)
    worker_factory = selected.pop("worker_factory", None)
    if selected:
        raise RuntimeError("Unexpected timing dependency.")

    def session_factory(profile: BuildProfile) -> BuildValidationSession:
        return validate_loaded_profile(profile, locator, handle_backend)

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
                result = foreground_service.check(identity.process_id)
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

    kwargs: dict[str, object] = {
        "prepared_state": parse_prepared_target_state(metadata.timing_target_state),
        "profile": metadata.build_profile,
        "thread_factory": thread_factory,
        "session_factory": session_factory,
        "identity_factory": identity_factory,
        "foreground_factory": foreground_factory,
        "read_path_factory": lambda: (
            lambda session: verify_read_path(session, reader_factory)
        ),
        "observation_factory": lambda: (
            lambda session, verification: observe_target_lock(
                session,
                verification,
                metadata.active_profile,
                metadata.target_profile,
                reader_factory,
            )
        ),
        "monotonic_clock": clock,
        "control_dispatcher": dispatcher,
    }
    if worker_factory is not None:
        kwargs["worker_factory"] = worker_factory
    measurement = TargetLockTimingMeasurement(**kwargs)
    # Retain the QObject-backed dispatcher for the lifetime of queued delivery.
    measurement._application_dispatcher = dispatcher  # type: ignore[attr-defined]
    return measurement


class _TargetLockTimingApplicationResources:
    """ApplicationShell owner for one claimed P2/P3/P4 timing lifecycle."""

    def __init__(
        self,
        application: QApplication,
        args: argparse.Namespace,
        *,
        lease_backend_factory: Callable[[], object] = WindowsObservationLeaseBackend,
        lease_coordinator_factory: Callable[..., object] = ObservationLeaseCoordinator,
        measurement_factory: Callable[..., object] = _default_target_lock_timing_factory,
        timing_dependencies: dict[str, object] | None = None,
    ) -> None:
        self._application = application
        self._control_thread = get_ident()
        self._coordinator: object | None = None
        self._generation: int | None = None
        self._measurement: object | None = None
        self._terminal_type: type[object] | None = None
        self._cleanup_type: type[object] | None = None
        self._pending_type: type[object] | None = None
        self._record_type: type[object] | None = None
        self._failure_type: type[object] | None = None
        self._cleanup_completed: object | None = None
        self._lease_released: object | None = None
        self._building = False
        self._started = False
        self._completed = False
        self._shutdown_result: bool | None = None
        self._message_emitted = False
        self._terminal_consumed = False
        self._cleanup_consumed = False
        self._stop_attempted = False
        self._stop_accepted = False
        self._owner_route_valid = False
        self._cleanup_authorization_attempted = False
        self._cleanup_acknowledgement_attempted = False
        self._cleanup_acknowledgement_active = False
        self._cleanup_acknowledged = False
        self._protected_cleanup_ok: bool | None = None
        self._construction_failed = False
        self._final_status_inspected = False
        self._terminal_failure: str | None = None

        try:
            metadata = _validate_live_metadata(args)
        except Exception:
            self._fail_startup("metadata_refused")
        try:
            backend = lease_backend_factory()
            coordinator = lease_coordinator_factory(
                backend=backend,
                sink=self._lease_status_changed,
            )
        except Exception:
            self._fail_startup("lease_acquire_error")
        self._coordinator = coordinator
        try:
            accepted = coordinator.request_acquire()
            acquired_status = coordinator.status
        except Exception:
            self._fail_startup("lease_acquire_error")
        if accepted is not True or not _LiveApplicationResources._acquired_status(
            acquired_status
        ):
            try:
                coordinator.stop()
            except Exception:
                pass
            self._fail_startup("lease_acquire_refused")
        try:
            generation = coordinator.claim_protected_owner()
        except Exception:
            generation = None
        if type(generation) is not int or generation <= 0:
            try:
                coordinator.stop()
            except Exception:
                pass
            self._fail_startup("owner_claim_refused")
        self._generation = generation

        self._building = True
        try:
            from dragonsword_accessibility.services.target_lock_timing_measurement import (
                _PendingTimingResult,
                _TargetLockTimingRecord,
                _TimingCleanupResult,
                _TimingFailure,
                _TimingLeaseRelease,
                _TimingTerminalNotification,
                _TimingWorkerCleanup,
            )

            self._terminal_type = _TimingTerminalNotification
            self._cleanup_type = _TimingCleanupResult
            self._pending_type = _PendingTimingResult
            self._record_type = _TargetLockTimingRecord
            self._failure_type = _TimingFailure
            self._cleanup_completed = _TimingWorkerCleanup.COMPLETED
            self._lease_released = _TimingLeaseRelease.RELEASED
            measurement = measurement_factory(
                self,
                metadata,
                application,
                dict(timing_dependencies or {}),
            )
            methods = (
                measurement.start,
                measurement.authorize_cleanup,
                measurement.take_pending_result,
            )
            if not all(callable(method) for method in methods):
                raise RuntimeError("Timing measurement is malformed.")
            self._measurement = measurement
        except Exception:
            self._building = False
            self._construction_failed = True
            self._terminal_failure = "measurement_construction_failed"
            self._stop_lease_then_authorize_cleanup()
        finally:
            self._building = False

    def _authorizes_timing_build(self) -> bool:
        return (
            get_ident() == self._control_thread
            and self._building
            and type(self._generation) is int
            and self._generation > 0
            and self._shutdown_result is None
        )

    def start(self) -> bool:
        if (
            get_ident() != self._control_thread
            or self._started
            or self._completed
        ):
            return False
        if self._construction_failed or self._stop_attempted:
            return True
        if self._measurement is None:
            return False
        self._started = True
        try:
            accepted = self._measurement.start(
                self._measurement_terminal,
                self._measurement_cleanup,
                self._terminal_callback_failed,
            )
        except Exception:
            accepted = False
        if accepted is not True and not self._completed:
            self._terminal_failure = self._terminal_failure or "worker_start_refused"
            self._stop_lease_then_authorize_cleanup()
            return not self._completed
        if self._completed and self._shutdown_result is False:
            return False
        return True

    def shutdown(self) -> bool:
        if get_ident() != self._control_thread:
            return False
        if self._shutdown_result is not None:
            return self._shutdown_result
        if not self._started:
            self._terminal_failure = "diagnostic_not_started"
            self._stop_lease_then_authorize_cleanup()
            return False
        if not self._stop_attempted:
            self._terminal_failure = "stop_requested"
            self._stop_lease_then_authorize_cleanup()
        return False

    def _measurement_terminal(self, notification: object) -> None:
        try:
            if (
                get_ident() != self._control_thread
                or self._completed
                or self._terminal_consumed
                or self._terminal_type is None
                or type(notification) is not self._terminal_type
                or notification.generation != 1
            ):
                raise RuntimeError("Malformed timing terminal delivery.")
            self._terminal_consumed = True
            failure = notification.failure
            if failure is not None:
                if self._failure_type is None or type(failure) is not self._failure_type:
                    raise RuntimeError("Malformed timing failure.")
                self._terminal_failure = failure.value
        except Exception:
            self._terminal_failure = "measurement_delivery_error"
        self._stop_lease_then_authorize_cleanup()

    def _terminal_callback_failed(self) -> None:
        if self._completed:
            return
        self._terminal_failure = "measurement_delivery_error"
        self._stop_lease_then_authorize_cleanup()

    def _stop_lease_then_authorize_cleanup(self) -> None:
        if self._completed or self._stop_attempted:
            return
        self._stop_attempted = True
        coordinator = self._coordinator
        measurement = self._measurement
        try:
            stopped = coordinator.stop() if coordinator is not None else False
            status = coordinator.status if coordinator is not None else None
        except Exception:
            stopped = False
            status = None
        self._stop_accepted = stopped is True
        self._owner_route_valid = self._stopping_owner_status(status)
        if not self._stop_accepted or not self._owner_route_valid:
            self._terminal_failure = "lease_stop_error"
        if measurement is None or not self._started:
            self._protected_cleanup_ok = True
            acknowledged = self._acknowledge_cleanup(True)
            if not acknowledged and not self._completed:
                self._finish_release_uncertainty(
                    "owner_cleanup_error"
                    if self._owner_route_valid
                    else "lease_stop_error"
                )
            return
        self._cleanup_authorization_attempted = True
        try:
            authorized = measurement.authorize_cleanup()
        except Exception:
            authorized = False
        if authorized is not True and not self._completed:
            self._finish_release_uncertainty("worker_cleanup_error")

    def _measurement_cleanup(self, result: object) -> None:
        if self._completed:
            return
        cleanup_ok = False
        failure_reason: str | None = None
        if (
            get_ident() != self._control_thread
            or self._cleanup_consumed
            or not self._stop_attempted
            or self._cleanup_type is None
            or type(result) is not self._cleanup_type
            or result.generation != 1
        ):
            failure_reason = "worker_cleanup_error"
        else:
            self._cleanup_consumed = True
            cleanup_ok = result.worker_cleanup is self._cleanup_completed
            failure = result.failure
            if failure is not None:
                if self._failure_type is None or type(failure) is not self._failure_type:
                    failure_reason = "worker_cleanup_error"
                else:
                    failure_reason = failure.value
            if not cleanup_ok:
                failure_reason = "worker_cleanup_error"
        if failure_reason is not None:
            self._terminal_failure = self._terminal_failure or failure_reason
        self._protected_cleanup_ok = cleanup_ok
        acknowledged = self._acknowledge_cleanup(cleanup_ok)
        if not acknowledged and not self._completed:
            self._finish_release_uncertainty(
                "owner_cleanup_error"
                if self._owner_route_valid
                else "lease_stop_error"
            )

    def _acknowledge_cleanup(self, cleanup_ok: bool) -> bool:
        coordinator = self._coordinator
        generation = self._generation
        if (
            coordinator is None
            or type(generation) is not int
            or not self._owner_route_valid
            or self._cleanup_acknowledgement_attempted
        ):
            return False
        self._cleanup_acknowledgement_attempted = True
        self._cleanup_acknowledgement_active = True
        try:
            accepted = coordinator.owner_cleanup_complete(generation, cleanup_ok) is True
        except Exception:
            accepted = False
        finally:
            self._cleanup_acknowledgement_active = False
        self._cleanup_acknowledged = accepted
        if accepted:
            self._inspect_terminal_release()
        return accepted

    def _lease_status_changed(self, _status: object) -> None:
        if (
            get_ident() != self._control_thread
            or self._completed
            or not self._cleanup_acknowledgement_attempted
            or self._cleanup_acknowledgement_active
        ):
            return
        self._inspect_terminal_release()

    def _inspect_terminal_release(self) -> None:
        if self._completed or self._cleanup_acknowledgement_active:
            return
        status = self._read_status()
        if (
            self._cleanup_acknowledged
            and self._protected_cleanup_ok is True
            and _LiveApplicationResources._released_status(status)
        ):
            self._final_status_inspected = True
            if self._terminal_failure is None:
                self._finish_success()
            else:
                self._finish_failure(self._terminal_failure)
            return
        if (
            self._cleanup_acknowledged
            and getattr(status, "state", None) is ObservationLeaseState.RELEASING
            and getattr(status, "reason", None)
            is ObservationLeaseReason.RELEASE_REQUESTED
            and getattr(status, "cleanup_pending", None) is True
        ):
            return
        self._finish_release_uncertainty(
            "worker_cleanup_error"
            if self._protected_cleanup_ok is False
            else "lease_release_error"
        )

    def _finish_release_uncertainty(self, reason: str) -> None:
        self._read_status()
        self._final_status_inspected = True
        self._finish_failure(reason)

    def _read_status(self) -> object | None:
        coordinator = self._coordinator
        if coordinator is None:
            return None
        try:
            return coordinator.status
        except Exception:
            return None

    @staticmethod
    def _stopping_owner_status(status: object) -> bool:
        return (
            type(status) is not bool
            and getattr(status, "state", None) is ObservationLeaseState.STOPPING
            and getattr(status, "reason", None)
            is ObservationLeaseReason.OWNER_CLEANUP_PENDING
            and getattr(status, "cleanup_pending", None) is True
        )

    def _finish_success(self) -> None:
        measurement = self._measurement
        if (
            measurement is None
            or self._pending_type is None
            or self._record_type is None
            or self._cleanup_completed is None
            or self._lease_released is None
        ):
            self._finish_failure("record_error")
            return
        try:
            pending = measurement.take_pending_result()
            if type(pending) is not self._pending_type:
                raise RuntimeError("Pending timing result is unavailable.")
            record = self._record_type.from_pending(
                pending,
                self._cleanup_completed,
                self._lease_released,
            )
            output = record.to_json()
        except Exception:
            self._finish_failure("record_error")
            return
        self._completed = True
        self._shutdown_result = True
        try:
            print(output)
        except Exception:
            self._shutdown_result = False
            self._emit_failure("delivery_error")
        self._application.quit()

    def _finish_failure(self, reason: str) -> None:
        if self._completed:
            return
        self._completed = True
        self._shutdown_result = False
        self._emit_failure(reason)
        self._application.quit()

    def _emit_failure(self, reason: str) -> None:
        if self._message_emitted:
            return
        self._message_emitted = True
        print(
            json.dumps(
                {"reason": reason, "status": "failed"},
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )

    def _fail_startup(self, reason: str) -> None:
        self._finish_failure(reason)
        raise _LiveApplicationError("Target-lock timing diagnostic failed.") from None


class _LiveApplicationResources:
    """Sole application owner of one claimed P2/P3-A live generation."""

    def __init__(
        self,
        application: QApplication,
        args: argparse.Namespace,
        *,
        lease_backend_factory: Callable[[], object] = WindowsObservationLeaseBackend,
        lease_coordinator_factory: Callable[..., object] = ObservationLeaseCoordinator,
        live_engine_factory: Callable[..., CombatEngine] = _default_live_engine_factory,
        live_dependencies: dict[str, object] | None = None,
    ) -> None:
        self._application = application
        self._control_thread = get_ident()
        self._backend: object | None = None
        self._coordinator: object | None = None
        self._generation: int | None = None
        self._metadata: _ValidatedLiveMetadata | None = None
        self._engine: CombatEngine | None = None
        self._cleanup = _ProvisionalCleanup()
        self._building = False
        self._shutdown_started = False
        self._shutdown_result: bool | None = None
        self._message_emitted = False
        self._category: str | None = None

        try:
            self._metadata = _validate_live_metadata(args)
        except Exception as exc:
            self._fail_startup(_STARTUP_MESSAGE, exc)

        try:
            self._backend = lease_backend_factory()
            self._coordinator = lease_coordinator_factory(
                backend=self._backend,
                sink=lambda _status: None,
            )
        except Exception as exc:
            self._fail_startup(_ACQUIRE_MESSAGE, exc)

        coordinator = self._coordinator
        assert coordinator is not None
        try:
            accepted = coordinator.request_acquire()
            status = coordinator.status
        except Exception as exc:
            self._fail_startup(_ACQUIRE_MESSAGE, exc)
        if accepted is not True or not self._acquired_status(status):
            try:
                coordinator.stop()
            except Exception:
                pass
            self._refuse_acquisition(status)
        try:
            generation = coordinator.claim_protected_owner()
        except Exception as exc:
            generation = None
            claim_error = exc
        else:
            claim_error = RuntimeError("Protected owner claim was refused.")
        if type(generation) is not int or generation <= 0:
            try:
                stopped = coordinator.stop() is True
            except Exception:
                stopped = False
            if stopped:
                try:
                    self._released_status(coordinator.status)
                except Exception:
                    pass
            self._fail_startup(_ACQUIRE_MESSAGE, claim_error)
        self._generation = generation

        self._building = True
        try:
            assert self._metadata is not None
            engine = live_engine_factory(
                self,
                self._metadata,
                self._cleanup,
                args,
                application,
                dict(live_dependencies or {}),
            )
            if engine is None or not callable(getattr(engine, "shutdown", None)):
                raise RuntimeError("Live engine construction returned no owner.")
            self._engine = engine
            self._cleanup.transfer()
        except Exception as exc:
            self._building = False
            self._protected_startup_failed(exc)
        finally:
            self._building = False

    @property
    def engine(self) -> CombatEngine:
        if self._engine is None:
            raise RuntimeError("Live engine is unavailable.")
        return self._engine

    @property
    def category(self) -> str | None:
        return self._category

    def _authorizes_live_build(self) -> bool:
        return (
            get_ident() == self._control_thread
            and self._building
            and type(self._generation) is int
            and self._generation > 0
            and self._shutdown_result is None
        )

    def startup_failed(self) -> bool:
        result = self.shutdown(report=False)
        self._emit(_STARTUP_MESSAGE)
        return result

    def shutdown(self, *, report: bool = True) -> bool:
        if get_ident() != self._control_thread:
            return False
        if self._shutdown_result is not None:
            return self._shutdown_result
        if self._shutdown_started:
            return False
        self._shutdown_started = True
        coordinator = self._coordinator
        generation = self._generation
        cleanup_ok = False
        stop_ok = False
        if coordinator is not None and type(generation) is int:
            try:
                stop_ok = coordinator.stop() is True
            except Exception:
                stop_ok = False
        if self._engine is not None:
            try:
                cleanup_ok = self._engine.shutdown() is True
            except Exception:
                cleanup_ok = False
        else:
            cleanup_ok = self._cleanup.close()
        acknowledged = False
        if coordinator is not None and type(generation) is int and stop_ok:
            try:
                acknowledged = (
                    coordinator.owner_cleanup_complete(generation, cleanup_ok)
                    is True
                )
            except Exception:
                acknowledged = False
        if not cleanup_ok or not acknowledged:
            self._shutdown_result = False
            if report:
                self._emit(_CLEANUP_MESSAGE)
            return False
        try:
            final_status = coordinator.status
        except Exception:
            final_status = None
        released = self._released_status(final_status)
        self._shutdown_result = released
        if not released and report:
            self._emit(_RELEASE_MESSAGE)
        return released

    def _protected_startup_failed(self, error: Exception) -> None:
        coordinator = self._coordinator
        generation = self._generation
        try:
            stopped = coordinator.stop() is True if coordinator is not None else False
        except Exception:
            stopped = False
        cleanup_ok = self._cleanup.close()
        if coordinator is not None and type(generation) is int and stopped:
            try:
                coordinator.owner_cleanup_complete(generation, cleanup_ok)
            except Exception:
                pass
        self._shutdown_started = True
        self._shutdown_result = False
        self._fail_startup(_STARTUP_MESSAGE, error)

    def _refuse_acquisition(self, status: object) -> None:
        reason = getattr(status, "reason", None)
        if reason is ObservationLeaseReason.BUSY:
            message = _BUSY_MESSAGE
        elif reason is ObservationLeaseReason.ABANDONED:
            message = _ABANDONED_MESSAGE
        else:
            message = _ACQUIRE_MESSAGE
        self._fail_startup(message, RuntimeError("Acquisition refused."))

    def _fail_startup(self, message: str, _error: Exception) -> None:
        self._emit(message)
        raise _LiveApplicationError(message) from None

    def _emit(self, message: str) -> None:
        if self._message_emitted:
            return
        self._message_emitted = True
        self._category = message
        print(message, file=sys.stderr)

    @staticmethod
    def _acquired_status(status: object) -> bool:
        return (
            getattr(status, "state", None) is ObservationLeaseState.ACQUIRED
            and getattr(status, "reason", None) is ObservationLeaseReason.ACQUIRED
            and getattr(status, "cleanup_pending", None) is False
        )

    @staticmethod
    def _released_status(status: object) -> bool:
        return (
            getattr(status, "state", None) is ObservationLeaseState.STOPPED
            and getattr(status, "reason", None) is ObservationLeaseReason.RELEASED
            and getattr(status, "cleanup_pending", None) is False
        )


class ApplicationShell:
    """Own one engine and exactly one active top-level application view."""

    def __init__(
        self,
        application: QApplication,
        args: argparse.Namespace,
        *,
        configuration: ConfigurationService | None = None,
        engine: CombatEngine | None = None,
        lease_backend_factory: Callable[[], object] = WindowsObservationLeaseBackend,
        lease_coordinator_factory: Callable[..., object] = ObservationLeaseCoordinator,
        live_engine_factory: Callable[..., CombatEngine] = _default_live_engine_factory,
        live_dependencies: dict[str, object] | None = None,
        timing_measurement_factory: Callable[..., object] = (
            _default_target_lock_timing_factory
        ),
        timing_dependencies: dict[str, object] | None = None,
        monitor_factory: Callable[..., object] = _default_target_lock_monitor_factory,
        monitor_dependencies: dict[str, object] | None = None,
    ) -> None:
        self._application = application
        self._control_thread = get_ident()
        self._timing_resources: _TargetLockTimingApplicationResources | None = None
        self._monitor_resources: _TargetLockMonitorApplicationResources | None = None
        self._live_resources: _LiveApplicationResources | None = None
        self._shutdown_result: bool | None = None
        self._shutdown_started = False
        self._shutdown_connections: list[
            tuple[object, Callable[[], bool], object | None]
        ] = []
        self._opening_diagnostics = False
        self._dry_run_basic_attack = (
            getattr(args, "dry_run_basic_attack", False) is True
        )
        self._controlled_basic_attack_once = (
            getattr(args, "controlled_basic_attack_once", False) is True
        )
        self._basic_attack_assist = (
            getattr(args, "basic_attack_assist", False) is True
        )
        self.settings_window: SettingsWindow | None = None
        self.diagnostic_window: MainWindow | None = None
        if getattr(args, "measure_target_lock_timing_once", False) is True:
            if engine is not None:
                raise RuntimeError(
                    "Timing diagnostics do not accept engine injection."
                )
            self._configuration = None
            self._preferences = None
            self._engine = None
            self._timing_resources = _TargetLockTimingApplicationResources(
                application,
                args,
                lease_backend_factory=lease_backend_factory,
                lease_coordinator_factory=lease_coordinator_factory,
                measurement_factory=timing_measurement_factory,
                timing_dependencies=timing_dependencies,
            )
            self._connect_shutdown_signal(self._application.aboutToQuit)
            return
        self._configuration = (
            configuration if configuration is not None else ConfigurationService()
        )
        loaded = self._configuration.load()
        self._preferences: InterfacePreferences = loaded.preferences
        if (
            getattr(args, "monitor_target_lock", False) is True
            or self._dry_run_basic_attack
            or self._controlled_basic_attack_once
            or self._basic_attack_assist
        ):
            if engine is not None:
                raise RuntimeError(
                    "Target-lock monitoring does not accept engine injection."
                )
            self._live_resources = None
            selected_monitor_dependencies = dict(monitor_dependencies or {})
            if (
                self._dry_run_basic_attack
                or self._controlled_basic_attack_once
                or self._basic_attack_assist
            ):
                from dragonsword_accessibility.services.basic_attack_dry_run import (
                    APPROVED_BASIC_ATTACK_ASSIST_POLICY,
                    APPROVED_BASIC_ATTACK_DRY_RUN_POLICY,
                )

                dry_run_clock = selected_monitor_dependencies.pop(
                    "dry_run_clock", time.monotonic_ns
                )
                if self._controlled_basic_attack_once or self._basic_attack_assist:
                    layout = KeyboardLayout(args.keyboard_layout)
                    controlled_input = ControlledBasicAttackInputService(
                        ActionBindingPreset(layout),
                        clock=dry_run_clock,
                        one_action_limit=not self._basic_attack_assist,
                    )
                    selected_monitor_dependencies["controlled_input_service"] = (
                        controlled_input
                    )
                    input_service = controlled_input
                else:
                    input_service = DisabledInputService()
                self._engine = CombatEngine(
                    BuildValidationMemoryService(),
                    input_service,
                    dry_run_policy=(
                        None
                        if self._basic_attack_assist
                        else APPROVED_BASIC_ATTACK_DRY_RUN_POLICY
                    ),
                    basic_attack_assist_policy=(
                        replace(
                            APPROVED_BASIC_ATTACK_ASSIST_POLICY,
                            action_interval_ns=(
                                args.basic_attack_interval_ms * 1_000_000
                            ),
                            maximum_action_count=args.basic_attack_max_actions,
                        )
                        if self._basic_attack_assist
                        else None
                    ),
                    dry_run_clock=dry_run_clock,
                    controlled_input_once=self._controlled_basic_attack_once,
                )
            else:
                self._engine = build_engine()
            self._monitor_resources = _TargetLockMonitorApplicationResources(
                application,
                args,
                lease_backend_factory=lease_backend_factory,
                lease_coordinator_factory=lease_coordinator_factory,
                monitor_factory=monitor_factory,
                monitor_dependencies=selected_monitor_dependencies,
                dry_run_engine=(
                    self._engine
                    if self._dry_run_basic_attack
                    or self._controlled_basic_attack_once
                    or self._basic_attack_assist
                    else None
                ),
                controlled_input_once=(
                    self._controlled_basic_attack_once or self._basic_attack_assist
                ),
                status_sink=self._show_target_lock_monitor_status,
            )
            self._application.setQuitOnLastWindowClosed(False)
            self._connect_shutdown_signal(self._application.aboutToQuit)
            self.diagnostic_window = self._new_diagnostic_window()
            return
        live_mode = _live_intent(
            args.build_profile,
            measure_target_lock_timing_once_requested=(
                args.measure_target_lock_timing_once
            ),
            monitor_target_lock_requested=args.monitor_target_lock,
            dry_run_basic_attack_requested=args.dry_run_basic_attack,
            controlled_basic_attack_once_requested=(
                args.controlled_basic_attack_once
            ),
            basic_attack_assist_requested=args.basic_attack_assist,
            verify_read_path_requested=args.verify_read_path,
            observe_active_slot_requested=args.observe_active_slot,
            observe_target_lock_requested=args.observe_target_lock,
            verify_active_combo_component_requested=(
                args.verify_active_combo_component
            ),
            observe_combo_signal_candidates_requested=(
                args.observe_combo_signal_candidates
            ),
            observe_inactive_combo_signal_candidates_requested=(
                args.observe_inactive_combo_signal_candidates
            ),
            arm_inactive_combo_signal_candidates_requested=(
                args.arm_inactive_combo_signal_candidates
            ),
            global_observation_hotkey_requested=args.global_observation_hotkey,
            match_combo_correlation_requested=args.match_combo_correlation,
        )
        if live_mode:
            if engine is not None:
                raise RuntimeError(
                    "Live engines must be supplied by the private application owner."
                )
            self._live_resources = _LiveApplicationResources(
                application,
                args,
                lease_backend_factory=lease_backend_factory,
                lease_coordinator_factory=lease_coordinator_factory,
                live_engine_factory=live_engine_factory,
                live_dependencies=live_dependencies,
            )
            self._engine = self._live_resources.engine
        else:
            self._engine = engine if engine is not None else build_engine()
        self._connect_shutdown_signal(self._application.aboutToQuit)
        self._connect_shutdown_signal(self._application.lastWindowClosed)

        try:
            if requests_diagnostic_interface(args):
                self.diagnostic_window = self._new_diagnostic_window()
            else:
                self.settings_window = SettingsWindow(
                    self._configuration,
                    self._preferences,
                    request_toggle=self._engine.request_automation_toggle,
                    emergency_stop=self._engine.emergency_stop,
                    request_quit=self._application.quit,
                    open_advanced_diagnostics=self.open_advanced_diagnostics,
                    window_closed=self.shutdown,
                )
                self.settings_window.show_configuration_status(loaded.status)
        except Exception:
            if self._live_resources is not None:
                self._live_resources.startup_failed()
                raise _LiveApplicationError(_STARTUP_MESSAGE) from None
            else:
                self.shutdown()
            raise

    @property
    def active_window(self) -> QMainWindow:
        if self._timing_resources is not None:
            raise RuntimeError("The timing diagnostic has no application window.")
        if self.diagnostic_window is not None:
            return self.diagnostic_window
        assert self.settings_window is not None
        return self.settings_window

    @property
    def target_lock_monitor_status(self) -> TargetLockMonitorStatus | None:
        if self._monitor_resources is None:
            return None
        return self._monitor_resources.status

    @property
    def current_target_lock_fact(self) -> TargetLockFact | None:
        if self._monitor_resources is None:
            return None
        return self._monitor_resources.current_fact

    @property
    def engine(self) -> CombatEngine:
        if self._engine is None:
            raise RuntimeError("The timing diagnostic has no application engine.")
        return self._engine

    def show(self) -> None:
        if self._timing_resources is not None:
            if self._timing_resources.start() is not True:
                raise _LiveApplicationError(
                    "Target-lock timing diagnostic could not start."
                )
            return
        if self._monitor_resources is not None:
            try:
                self.active_window.show()
                if self._monitor_resources.start() is not True:
                    raise _LiveApplicationError(
                        "Target-lock monitor could not start."
                    )
            except Exception:
                self._monitor_resources.shutdown()
                raise
            return
        try:
            self.active_window.show()
        except Exception:
            if self._live_resources is not None:
                self._live_resources.startup_failed()
                raise _LiveApplicationError(_STARTUP_MESSAGE) from None
            else:
                self.shutdown()
            raise

    def close(self) -> None:
        if self._timing_resources is not None:
            self.shutdown()
            return
        self.active_window.close()

    def open_advanced_diagnostics(self) -> None:
        if self.diagnostic_window is not None or self._opening_diagnostics:
            return
        assert self.settings_window is not None
        settings = self.settings_window
        diagnostic: MainWindow | None = None
        self._opening_diagnostics = True
        try:
            self._preferences = settings.preferences
            diagnostic = self._new_diagnostic_window()
            settings.deactivate_shortcuts()
            settings.hide()
            diagnostic.show()
            if not diagnostic.isVisible():
                raise RuntimeError("Advanced Diagnostics did not become visible.")
        except Exception:
            if diagnostic is not None:
                try:
                    diagnostic.close()
                except Exception:
                    pass
                try:
                    diagnostic.deleteLater()
                except Exception:
                    pass
            settings.activate_shortcuts()
            settings.show()
            settings.show_advanced_diagnostics_failure()
            return
        finally:
            self._opening_diagnostics = False
        self.diagnostic_window = diagnostic

    def shutdown(self) -> bool:
        if get_ident() != self._control_thread:
            return False
        if self._shutdown_result is not None:
            return self._shutdown_result
        if self._monitor_resources is not None:
            result = self._monitor_resources.shutdown()
            if result is True:
                self._disconnect_shutdown_signals()
                self._shutdown_result = True
            return result
        if self._shutdown_started:
            return False
        self._shutdown_started = True
        self._disconnect_shutdown_signals()
        if self._timing_resources is not None:
            result = self._timing_resources.shutdown()
        elif self._live_resources is not None:
            result = self._live_resources.shutdown()
        else:
            try:
                result = self._engine.shutdown() is True
            except Exception:
                result = False
        self._shutdown_result = result
        return result

    def _connect_shutdown_signal(self, signal: object) -> None:
        callback = self.shutdown
        connection = signal.connect(callback)  # type: ignore[attr-defined]
        self._shutdown_connections.append((signal, callback, connection))

    def _disconnect_shutdown_signals(self) -> None:
        connections = self._shutdown_connections
        self._shutdown_connections = []
        for signal, callback, connection in connections:
            try:
                if connection is None:
                    signal.disconnect(callback)  # type: ignore[attr-defined]
                else:
                    QObject.disconnect(connection)
            except (RuntimeError, TypeError):
                pass

    def _new_diagnostic_window(self) -> MainWindow:
        return MainWindow(
            self._engine,
            self._preferences,
            shutdown_on_close=False,
            shutdown_callback=self._diagnostic_closed,
            emergency_stop_callback=(
                self._monitor_resources.emergency_stop
                if self._monitor_resources is not None
                else None
            ),
            target_lock_monitoring=self._monitor_resources is not None,
            dry_run_basic_attack=self._dry_run_basic_attack,
            controlled_basic_attack_once=self._controlled_basic_attack_once,
            basic_attack_assist=self._basic_attack_assist,
            quit_callback=(
                self._monitor_resources.quit
                if (
                    self._dry_run_basic_attack
                    or self._controlled_basic_attack_once
                    or self._basic_attack_assist
                )
                and self._monitor_resources is not None
                else None
            ),
        )

    def _show_target_lock_monitor_status(
        self,
        status: TargetLockMonitorStatus,
        fact: TargetLockFact | None,
    ) -> None:
        window = self.diagnostic_window
        if window is not None:
            window.show_target_lock_monitor_status(status, fact)

    def _diagnostic_closed(self) -> None:
        if self.diagnostic_window is not None:
            if self._monitor_resources is not None:
                if (
                    self._dry_run_basic_attack
                    or self._controlled_basic_attack_once
                    or self._basic_attack_assist
                ):
                    self._engine.request_quit()
                self._monitor_resources.window_closed()
            else:
                self.shutdown()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.smoke_test:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    application = QApplication(sys.argv[:1])
    application.setApplicationName("DragonSword Accessibility")
    application.setOrganizationName("DragonSword Accessibility")
    temporary_configuration: tempfile.TemporaryDirectory[str] | None = None
    configuration: ConfigurationService | None = None
    if args.smoke_test:
        temporary_configuration = tempfile.TemporaryDirectory()
        configuration = ConfigurationService(
            Path(temporary_configuration.name) / "isolated-config"
        )

    shell: ApplicationShell | None = None
    exit_code = 1
    shutdown_ok = True
    try:
        shell = ApplicationShell(application, args, configuration=configuration)
        shell.show()

        if args.smoke_test:
            QTimer.singleShot(100, shell.close)

        exit_code = application.exec()
    except _LiveApplicationError:
        exit_code = 1
    finally:
        if shell is not None:
            shutdown_ok = shell.shutdown()
        if temporary_configuration is not None:
            temporary_configuration.cleanup()
    if not shutdown_ok:
        exit_code = exit_code if exit_code != 0 else 1
    if args.smoke_test and exit_code == 0:
        view = (
            "Advanced Diagnostics"
            if requests_diagnostic_interface(args)
            else "Settings"
        )
        print(f"UI smoke test passed: {view} window started and closed cleanly.")
    return exit_code
