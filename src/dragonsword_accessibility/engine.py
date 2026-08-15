"""Central owner of automation state and future combat decisions."""

from __future__ import annotations

from collections.abc import Callable
import time
from threading import RLock
from typing import TYPE_CHECKING

from dragonsword_accessibility.models import (
    ActiveSlotObservationState,
    ArmedInactiveComboState,
    AutomationControlFact,
    AutomationRequest,
    AutomationState,
    AutomationTransition,
    AutomationTransitionReason,
    BasicAttackAssistPolicy,
    BasicAttackAssistStatus,
    BasicAttackDecision,
    BasicAttackDecisionContext,
    BasicAttackDecisionReason,
    BasicAttackDecisionStatus,
    BasicAttackDryRunPolicy,
    BasicAttackDryRunStatus,
    BasicAttackPolicy,
    BasicAttackProposal,
    BuildValidationState,
    CadenceFactState,
    CadenceState,
    CombatAction,
    ComboSignalCandidateStatus,
    ComboVerifierStatus,
    ControlledBasicAttackStatus,
    EngineSnapshot,
    ForegroundFact,
    ForegroundFactState,
    GlobalHotkeyReason,
    GlobalHotkeyRegistrationState,
    GlobalHotkeyResult,
    GlobalHotkeyTriggerState,
    InactiveComboSignalCandidateStatus,
    ReadPathVerificationState,
    SafetySessionFact,
    SafetySessionFactState,
    TargetLockFact,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
    TargetLockObservationState,
)
from dragonsword_accessibility.services.input import (
    ControlledBasicAttackInputService,
    ControlledInputAuthority,
    ControlledInputRequest,
    ControlledInputService,
    DisabledInputService,
)
from dragonsword_accessibility.services.memory import GameMemoryService

if TYPE_CHECKING:
    from dragonsword_accessibility.services.basic_attack_dry_run import (
        GlobalBasicAttackDryRunHotkeyController,
    )
    from dragonsword_accessibility.services.global_hotkeys import (
        GlobalObservationHotkeyController,
    )


class CombatEngine:
    """Own diagnostic state and the explicit proposal-only automation contract.

    The static reducers remain pure. Only this owner constructs production
    decision contexts, and only in the explicit input-disabled dry-run mode.
    """

    MODE = "NO INPUT"

    @staticmethod
    def reduce_automation(
        control: AutomationControlFact,
        *,
        prerequisites_accepted: bool,
    ) -> AutomationTransition:
        """Reduce one entirely synthetic control fact without touching services."""

        valid_control = (
            type(control) is AutomationControlFact
            and type(control.automation_state) is AutomationState
            and type(control.request) is AutomationRequest
            and type(control.automation_generation) is int
            and control.automation_generation >= 0
            and type(control.emergency_generation) is int
            and control.emergency_generation >= 0
            and type(control.shutdown_requested) is bool
            and type(prerequisites_accepted) is bool
        )
        if not valid_control:
            return AutomationTransition(
                AutomationState.UNAVAILABLE,
                AutomationTransitionReason.INVALID_CONTROL,
                0,
                0,
                False,
            )

        automation_generation = control.automation_generation
        emergency_generation = control.emergency_generation

        if control.shutdown_requested:
            return AutomationTransition(
                AutomationState.DISABLED,
                AutomationTransitionReason.SHUTDOWN,
                automation_generation,
                emergency_generation,
                True,
            )

        if control.request is AutomationRequest.QUIT:
            return AutomationTransition(
                AutomationState.DISABLED,
                AutomationTransitionReason.SHUTDOWN,
                automation_generation + 1,
                emergency_generation,
                True,
            )

        if control.request is AutomationRequest.EMERGENCY_STOP:
            return AutomationTransition(
                AutomationState.DISABLED,
                AutomationTransitionReason.EMERGENCY_STOPPED,
                automation_generation + 1,
                emergency_generation + 1,
                False,
            )

        if not prerequisites_accepted:
            return AutomationTransition(
                AutomationState.UNAVAILABLE,
                AutomationTransitionReason.DEPENDENCIES_UNAVAILABLE,
                automation_generation,
                emergency_generation,
                False,
            )

        if control.request is AutomationRequest.TOGGLE:
            if control.automation_state is AutomationState.ENABLED:
                return AutomationTransition(
                    AutomationState.DISABLED,
                    AutomationTransitionReason.DISABLED,
                    automation_generation + 1,
                    emergency_generation,
                    False,
                )
            return AutomationTransition(
                AutomationState.ENABLED,
                AutomationTransitionReason.ENABLED,
                automation_generation + 1,
                emergency_generation,
                False,
            )

        return AutomationTransition(
            control.automation_state,
            AutomationTransitionReason.PRESERVED,
            automation_generation,
            emergency_generation,
            False,
        )

    @staticmethod
    def decide_basic_attack(context: BasicAttackDecisionContext) -> BasicAttackDecision:
        """Return at most one synthetic proposal; never observe, schedule, or send."""

        try:
            return CombatEngine._decide_basic_attack(context)
        except Exception:
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.MALFORMED_FACTS
            )

    @staticmethod
    def _no_basic_attack(reason: BasicAttackDecisionReason) -> BasicAttackDecision:
        return BasicAttackDecision(
            BasicAttackDecisionStatus.NO_PROPOSAL,
            reason,
            None,
        )

    @staticmethod
    def _decide_basic_attack(
        context: BasicAttackDecisionContext,
    ) -> BasicAttackDecision:
        if type(context) is not BasicAttackDecisionContext:
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.MALFORMED_FACTS
            )

        control = context.control
        if type(control) is AutomationControlFact:
            if control.shutdown_requested is True or control.request is AutomationRequest.QUIT:
                return CombatEngine._no_basic_attack(BasicAttackDecisionReason.SHUTDOWN)
            if control.request is AutomationRequest.EMERGENCY_STOP:
                return CombatEngine._no_basic_attack(
                    BasicAttackDecisionReason.EMERGENCY_STOPPED
                )

        if type(control) is AutomationControlFact:
            if control.automation_state is AutomationState.UNAVAILABLE:
                return CombatEngine._no_basic_attack(
                    BasicAttackDecisionReason.DEPENDENCIES_UNAVAILABLE
                )
            if control.automation_state is AutomationState.DISABLED:
                return CombatEngine._no_basic_attack(
                    BasicAttackDecisionReason.AUTOMATION_DISABLED
                )

        policy = context.policy
        if policy is None:
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.POLICY_UNAVAILABLE
            )
        if type(policy) is not BasicAttackPolicy:
            return CombatEngine._no_basic_attack(BasicAttackDecisionReason.POLICY_INVALID)
        if policy.accepted is False:
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.POLICY_UNAVAILABLE
            )
        policy_numbers = (
            policy.policy_generation,
            policy.target_maximum_age_ns,
            policy.foreground_maximum_age_ns,
            policy.proposal_maximum_age_ns,
        )
        if policy.accepted is not True or any(
            type(value) is not int or value <= 0 for value in policy_numbers
        ):
            return CombatEngine._no_basic_attack(BasicAttackDecisionReason.POLICY_INVALID)

        session = context.safety_session
        target = context.target_lock
        foreground = context.foreground
        cadence = context.cadence
        if not (
            type(control) is AutomationControlFact
            and type(control.automation_state) is AutomationState
            and type(control.request) is AutomationRequest
            and type(control.shutdown_requested) is bool
            and type(session) is SafetySessionFact
            and type(session.state) is SafetySessionFactState
            and type(target) is TargetLockFact
            and type(target.state) is TargetLockFactState
            and type(foreground) is ForegroundFact
            and type(foreground.state) is ForegroundFactState
            and type(cadence) is CadenceState
            and type(cadence.state) is CadenceFactState
        ):
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.MALFORMED_FACTS
            )

        if (
            control.automation_state is not AutomationState.ENABLED
            or control.request is not AutomationRequest.NONE
        ):
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.MALFORMED_FACTS
            )

        numeric_facts = (
            context.now_ns,
            control.automation_generation,
            control.emergency_generation,
            session.automation_generation,
            session.session_generation,
            session.monitor_generation,
            session.hotkey_generation,
            session.emergency_generation,
            session.input_generation,
            target.observed_at_ns,
            target.session_generation,
            target.monitor_generation,
            target.transaction_generation,
            foreground.checked_at_ns,
            foreground.session_generation,
            foreground.monitor_generation,
            cadence.current_time_ns,
            cadence.next_due_at_ns,
            cadence.policy_generation,
            cadence.attempt_generation,
        )
        if any(type(value) is not int or value < 0 for value in numeric_facts):
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.MALFORMED_FACTS
            )

        if not (
            context.now_ns == cadence.current_time_ns
            and control.automation_generation == session.automation_generation
            and control.emergency_generation == session.emergency_generation
            and session.session_generation == target.session_generation
            and session.session_generation == foreground.session_generation
            and session.monitor_generation == target.monitor_generation
            and session.monitor_generation == foreground.monitor_generation
            and policy.policy_generation == cadence.policy_generation
        ):
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.MALFORMED_FACTS
            )

        if (
            target.observed_at_ns > context.now_ns
            or foreground.checked_at_ns > context.now_ns
            or (
                cadence.state is CadenceFactState.DUE
                and cadence.next_due_at_ns > context.now_ns
            )
            or (
                cadence.state is CadenceFactState.NOT_DUE
                and cadence.next_due_at_ns <= context.now_ns
            )
        ):
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.MALFORMED_FACTS
            )

        session_reasons = {
            SafetySessionFactState.CHANGED: BasicAttackDecisionReason.SESSION_CHANGED,
            SafetySessionFactState.UNAVAILABLE: BasicAttackDecisionReason.SESSION_UNAVAILABLE,
            SafetySessionFactState.REFUSED: BasicAttackDecisionReason.SESSION_REFUSED,
            SafetySessionFactState.ERROR: BasicAttackDecisionReason.SESSION_ERROR,
        }
        if session.state is not SafetySessionFactState.ACCEPTED:
            return CombatEngine._no_basic_attack(session_reasons[session.state])

        target_reasons = {
            TargetLockFactState.ABSENT: BasicAttackDecisionReason.TARGET_ABSENT,
            TargetLockFactState.CHANGED: BasicAttackDecisionReason.TARGET_CHANGED,
            TargetLockFactState.UNAVAILABLE: BasicAttackDecisionReason.TARGET_UNAVAILABLE,
            TargetLockFactState.REFUSED: BasicAttackDecisionReason.TARGET_REFUSED,
            TargetLockFactState.ERROR: BasicAttackDecisionReason.TARGET_ERROR,
        }
        if target.state is not TargetLockFactState.PRESENT:
            return CombatEngine._no_basic_attack(target_reasons[target.state])

        target_age = context.now_ns - target.observed_at_ns
        if target_age > policy.target_maximum_age_ns:
            return CombatEngine._no_basic_attack(BasicAttackDecisionReason.TARGET_STALE)

        foreground_reasons = {
            ForegroundFactState.NOT_FOREGROUND: BasicAttackDecisionReason.FOREGROUND_MISMATCH,
            ForegroundFactState.UNAVAILABLE: BasicAttackDecisionReason.FOREGROUND_UNAVAILABLE,
            ForegroundFactState.ERROR: BasicAttackDecisionReason.FOREGROUND_ERROR,
        }
        if foreground.state is not ForegroundFactState.MATCHED:
            return CombatEngine._no_basic_attack(foreground_reasons[foreground.state])

        foreground_age = context.now_ns - foreground.checked_at_ns
        if foreground_age > policy.foreground_maximum_age_ns:
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.FOREGROUND_STALE
            )

        if cadence.state is CadenceFactState.UNAVAILABLE:
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.CADENCE_UNAVAILABLE
            )
        if cadence.state is CadenceFactState.NOT_DUE:
            return CombatEngine._no_basic_attack(
                BasicAttackDecisionReason.CADENCE_NOT_DUE
            )

        proposal = BasicAttackProposal(
            CombatAction.BASIC_ATTACK,
            context.now_ns,
            context.now_ns + policy.proposal_maximum_age_ns,
            policy.policy_generation,
            control.automation_generation,
            control.emergency_generation,
            session.session_generation,
            session.monitor_generation,
            target.transaction_generation,
            session.hotkey_generation,
            session.input_generation,
            cadence.attempt_generation,
        )
        return BasicAttackDecision(
            BasicAttackDecisionStatus.PROPOSED,
            BasicAttackDecisionReason.BASIC_ATTACK_PROPOSED,
            proposal,
        )

    def __init__(
        self,
        memory_service: GameMemoryService,
        input_service: ControlledInputService,
        *,
        dry_run_policy: BasicAttackDryRunPolicy | None = None,
        basic_attack_assist_policy: BasicAttackAssistPolicy | None = None,
        dry_run_clock: Callable[[], int] = time.monotonic_ns,
        controlled_input_once: bool = False,
    ) -> None:
        if dry_run_policy is not None and type(dry_run_policy) is not BasicAttackDryRunPolicy:
            raise TypeError("dry_run_policy must be a BasicAttackDryRunPolicy or None")
        if basic_attack_assist_policy is not None and type(
            basic_attack_assist_policy
        ) is not BasicAttackAssistPolicy:
            raise TypeError(
                "basic_attack_assist_policy must be a BasicAttackAssistPolicy or None"
            )
        if dry_run_policy is not None and basic_attack_assist_policy is not None:
            raise ValueError("BASIC_ATTACK policies are mutually exclusive")
        if not callable(dry_run_clock):
            raise TypeError("dry_run_clock must be callable")
        if type(controlled_input_once) is not bool:
            raise TypeError("controlled_input_once must be a bool")
        if controlled_input_once and basic_attack_assist_policy is not None:
            raise ValueError("one-shot and recurring controlled input are mutually exclusive")
        if controlled_input_once and dry_run_policy is None:
            raise ValueError("controlled input requires the bounded BASIC_ATTACK policy")
        if controlled_input_once and type(input_service) is not ControlledBasicAttackInputService:
            raise TypeError("controlled input requires the production controlled service")
        if basic_attack_assist_policy is not None and type(
            input_service
        ) is not ControlledBasicAttackInputService:
            raise TypeError("BASIC_ATTACK assist requires the production controlled service")
        selected_policy = dry_run_policy
        if basic_attack_assist_policy is not None:
            selected_policy = BasicAttackDryRunPolicy(
                basic_attack_assist_policy.decision_policy,
                basic_attack_assist_policy.action_interval_ns,
                basic_attack_assist_policy.maximum_action_count,
            )
        if selected_policy is not None:
            decision_policy = selected_policy.decision_policy
            if (
                type(decision_policy) is not BasicAttackPolicy
                or decision_policy.accepted is not True
                or any(
                    type(value) is not int or value <= 0
                    for value in (
                        decision_policy.policy_generation,
                        decision_policy.target_maximum_age_ns,
                        decision_policy.foreground_maximum_age_ns,
                        decision_policy.proposal_maximum_age_ns,
                        selected_policy.decision_interval_ns,
                        selected_policy.maximum_proposal_count,
                    )
                )
            ):
                raise ValueError("BASIC_ATTACK policy must be accepted and strictly bounded")
        if basic_attack_assist_policy is not None and (
            type(basic_attack_assist_policy.maximum_enabled_duration_ns) is not int
            or basic_attack_assist_policy.maximum_enabled_duration_ns <= 0
        ):
            raise ValueError("BASIC_ATTACK assist duration must be strictly bounded")
        self._assist_runtime_lock = RLock()
        self._memory_service = memory_service
        self._input_service = input_service
        self._dry_run_policy = selected_policy
        self._basic_attack_assist_policy = basic_attack_assist_policy
        self._basic_attack_assist = basic_attack_assist_policy is not None
        self._dry_run_clock = dry_run_clock
        self._controlled_input_once = controlled_input_once
        self._controlled_input_enabled = controlled_input_once or self._basic_attack_assist
        self._controlled_input_failure_handler: Callable[[], None] | None = None
        self._automation = (
            AutomationState.DISABLED
            if selected_policy is not None
            else AutomationState.UNAVAILABLE
        )
        self._global_hotkeys: GlobalObservationHotkeyController | None = None
        self._global_hotkey_failure: GlobalHotkeyResult | None = None
        self._dry_run_hotkeys: GlobalBasicAttackDryRunHotkeyController | None = None
        self._dry_run_ui_ready = False
        self._dry_run_monitor_ready = False
        self._dry_run_hotkeys_ready = False
        self._dry_run_prerequisites = False
        self._dry_run_session_generation: int | None = None
        self._dry_run_monitor_generation: int | None = None
        self._dry_run_hotkey_generation = 0
        self._dry_run_input_generation = 0
        self._dry_run_automation_generation = 0
        self._dry_run_emergency_generation = 0
        self._dry_run_attempt_generation = 0
        self._dry_run_next_due_at_ns: int | None = None
        self._dry_run_target: TargetLockFact | None = None
        self._dry_run_foreground: ForegroundFact | None = None
        self._dry_run_last_target_state: TargetLockFactState | None = None
        self._dry_run_proposal_count = 0
        self._dry_run_proposal: BasicAttackProposal | None = None
        self._dry_run_limit_reached = False
        self._assist_enabled_at_ns: int | None = None
        self._assist_generation_interval_ns: int | None = None
        self._assist_bound_reached = False
        self._assist_action_executing = False
        self._dry_run_quit_requested = False
        self._dry_run_decision = self._no_basic_attack(
            BasicAttackDecisionReason.DEPENDENCIES_UNAVAILABLE
            if selected_policy is not None
            else BasicAttackDecisionReason.POLICY_UNAVAILABLE
        )
        self._dry_run_listeners: list[Callable[[], None]] = []
        self._shutdown = False
        self._shutdown_result: bool | None = None
        memory_status = self._memory_service.status()
        target_observation = memory_status.target_lock_observation
        observation = memory_status.active_slot_observation
        combo = memory_status.combo_verification
        candidates = memory_status.combo_signal_candidates
        inactive_candidates = memory_status.inactive_combo_signal_candidates
        armed = memory_status.armed_inactive_combo
        if armed.state is ArmedInactiveComboState.READY:
            self._last_event = (
                "Armed inactive-slot observation is ready for one Arm request; "
                "automation and input remain unavailable."
            )
        elif armed.state is ArmedInactiveComboState.COUNTDOWN:
            self._last_event = (
                "The one-shot two-second countdown is active; return DragonSword "
                "to the foreground and keep the visible banner present."
            )
        elif armed.state is ArmedInactiveComboState.COMPLETED:
            self._last_event = (
                "One foreground-gated inactive-slot observation completed; values "
                "remain uninterpreted and do not establish R semantics."
            )
        elif armed.state in (
            ArmedInactiveComboState.REFUSED,
            ArmedInactiveComboState.CANCELLED,
            ArmedInactiveComboState.EXPIRED,
            ArmedInactiveComboState.ERROR,
        ):
            self._last_event = (
                "The armed inactive-slot invocation is terminal and cannot be "
                "armed or observed again."
            )
        elif inactive_candidates.status is InactiveComboSignalCandidateStatus.OBSERVED:
            self._last_event = (
                "Stable uninterpreted candidates were observed for one selected "
                "inactive party slot after its internal component proof; R/Tag Combo "
                "semantics and authoritative combat state remain unavailable."
            )
        elif inactive_candidates.status in (
            InactiveComboSignalCandidateStatus.UNAVAILABLE,
            InactiveComboSignalCandidateStatus.REFUSED,
            InactiveComboSignalCandidateStatus.ERROR,
        ):
            self._last_event = (
                "Inactive-slot candidate observation produced no accepted values; "
                "R/Tag Combo semantics and authoritative combat state remain unavailable."
            )
        elif candidates.status is ComboSignalCandidateStatus.OBSERVED:
            self._last_event = (
                "Two stable uninterpreted combo-signal candidates were observed; "
                "authoritative signal and combat state remain unavailable and no input occurred."
            )
        elif candidates.status in (
            ComboSignalCandidateStatus.UNAVAILABLE,
            ComboSignalCandidateStatus.REFUSED,
            ComboSignalCandidateStatus.ERROR,
        ):
            self._last_event = (
                "Combo-signal candidate observation produced no accepted values; "
                "authoritative signal and combat state remain unavailable."
            )
        elif combo.status is ComboVerifierStatus.CONFIRMED:
            self._last_event = (
                "Combo-component prerequisite confirmed; combat and signal state "
                "remain unavailable and no input occurred."
            )
        elif combo.status is ComboVerifierStatus.DIFFERENT:
            self._last_event = (
                "Combo-component prerequisite was categorically different; combat "
                "and signal state remain unavailable."
            )
        elif combo.status in (
            ComboVerifierStatus.UNAVAILABLE,
            ComboVerifierStatus.REFUSED,
            ComboVerifierStatus.ERROR,
        ):
            self._last_event = (
                "Combo-component prerequisite was not confirmed; combat and signal "
                "state remain unavailable."
            )
        elif target_observation.status is TargetLockObservationState.OBSERVED:
            target_summary = (
                "a stable target present"
                if target_observation.target_present
                else "no target"
            )
            self._last_event = (
                f"One diagnostic target-lock observation found {target_summary}; "
                "combat state remains unavailable and no input occurred."
            )
        elif target_observation.status in (
            TargetLockObservationState.UNAVAILABLE,
            TargetLockObservationState.REFUSED,
            TargetLockObservationState.ERROR,
        ):
            self._last_event = (
                "Target-lock observation did not produce stable evidence; combat "
                "state and input remain unavailable."
            )
        elif observation.status is ActiveSlotObservationState.CONFIRMED:
            self._last_event = (
                f"One diagnostic observation confirmed Slot {observation.active_slot}; "
                "combat state remains unavailable and no input occurred."
            )
        elif observation.status in (
            ActiveSlotObservationState.UNAVAILABLE,
            ActiveSlotObservationState.REFUSED,
            ActiveSlotObservationState.ERROR,
        ):
            self._last_event = (
                "Active-party-slot observation did not confirm a slot; combat state "
                "and input remain unavailable."
            )
        elif memory_status.read_path_verification is ReadPathVerificationState.VERIFIED:
            self._last_event = (
                "Read path verified with one PE signature read; combat state remains "
                "unavailable and no input occurred."
            )
        elif memory_status.read_path_verification in (
            ReadPathVerificationState.REFUSED,
            ReadPathVerificationState.ERROR,
        ):
            self._last_event = (
                "Read path verification did not verify; combat state and input remain "
                "unavailable."
            )
        elif (
            memory_status.connected
            and memory_status.build_validation is BuildValidationState.VALIDATED
        ):
            self._last_event = (
                "Exact build validated with a read-only process handle; combat "
                "state remains unavailable and no game-memory reads or input occurred."
            )
        else:
            self._last_event = "Application initialized; no game access attempted."
        if self._dry_run_policy is not None:
            self._last_event = (
                (
                    "Controlled one-action mode requested; input remains revoked while "
                    "exact-build, monitor, foreground, and global-control prerequisites "
                    "are validated."
                    if self._controlled_input_once
                    else (
                        "BASIC_ATTACK assist requested; automation remains disabled while "
                        "exact-build, monitor, foreground, and global-control prerequisites "
                        "are validated."
                        if self._basic_attack_assist
                        else "Dry-run mode requested; automation remains disabled while "
                    "exact-build, monitor, foreground, and global-control prerequisites "
                    "are validated."
                    )
                )
            )
        self._memory_service.add_armed_state_listener(self._armed_state_changed)

    def attach_dry_run_hotkeys(
        self,
        controller: GlobalBasicAttackDryRunHotkeyController,
    ) -> None:
        """Attach the sole dry-run control generation without registering it."""

        if self._dry_run_policy is None or self._dry_run_hotkeys is not None:
            raise RuntimeError("Dry-run hotkey ownership is unavailable or already claimed.")
        from dragonsword_accessibility.services.basic_attack_dry_run import (
            GlobalBasicAttackDryRunHotkeyController,
        )

        if type(controller) is not GlobalBasicAttackDryRunHotkeyController:
            raise TypeError("controller must be the production dry-run hotkey controller")
        self._dry_run_hotkeys = controller

    def add_dry_run_state_listener(self, listener: Callable[[], None]) -> None:
        if not callable(listener):
            raise TypeError("listener must be callable")
        self._dry_run_listeners.append(listener)

    def attach_controlled_input_failure_handler(self, handler: Callable[[], None]) -> None:
        if not self._controlled_input_enabled or self._controlled_input_failure_handler is not None:
            raise RuntimeError("Controlled-input failure ownership is unavailable.")
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._controlled_input_failure_handler = handler

    def dry_run_ui_ready(self) -> bool:
        if self._dry_run_policy is None or self._shutdown:
            return False
        self._dry_run_ui_ready = True
        return self._try_setup_dry_run_hotkeys()

    def dry_run_hotkey_registration_ready(self) -> bool:
        base_ready = (
            self._dry_run_policy is not None
            and self._dry_run_ui_ready
            and self._dry_run_monitor_ready
            and not self._dry_run_limit_reached
            and not self._dry_run_quit_requested
            and not self._shutdown
        )
        if not base_ready:
            return False
        if self._controlled_input_enabled:
            return (
                type(self._input_service) is ControlledBasicAttackInputService
                and self._input_service.available is True
                and self._input_service.allowed_actions
                == frozenset({CombatAction.BASIC_ATTACK.value})
            )
        return (
            type(self._input_service) is DisabledInputService
            and self._input_service.available is False
            and self._input_service.allowed_actions == frozenset()
        )

    def dry_run_hotkeys_registered(self) -> bool:
        if not self.dry_run_hotkey_registration_ready() or self._dry_run_hotkeys_ready:
            return False
        self._dry_run_hotkey_generation += 1
        self._dry_run_hotkeys_ready = True
        self._dry_run_prerequisites = True
        self._automation = AutomationState.DISABLED
        self._dry_run_decision = self._no_basic_attack(
            BasicAttackDecisionReason.AUTOMATION_DISABLED
        )
        self._last_event = (
            (
                "Controlled-input prerequisites accepted; global F9/F10/F8 are ready. "
                "Input remains revoked until F8 and a fresh target-present decision."
                if self._controlled_input_enabled
                else "Dry-run prerequisites accepted; global F9/F10/F8 are ready. "
                "Automation remains disabled until F8."
            )
        )
        self._notify_dry_run_state()
        return True

    def dry_run_hotkeys_refused(self, *, error: bool) -> None:
        if type(error) is not bool:
            raise TypeError("error must be a bool")
        self._dry_run_hotkeys_ready = False
        self._dry_run_prerequisites = False
        self._automation = AutomationState.UNAVAILABLE
        self._clear_dry_run_proposal()
        self._input_service.replace_authority(None)
        self._dry_run_decision = self._no_basic_attack(
            BasicAttackDecisionReason.DEPENDENCIES_UNAVAILABLE
        )
        self._last_event = (
            "Dry-run global controls failed safely; automation is unavailable."
        )
        self._notify_dry_run_state()

    def update_dry_run_target_lock(
        self,
        status: TargetLockMonitorStatus,
        fact: TargetLockFact | None,
    ) -> bool:
        with self._assist_runtime_lock:
            return self._update_dry_run_target_lock(status, fact)

    def _update_dry_run_target_lock(
        self,
        status: TargetLockMonitorStatus,
        fact: TargetLockFact | None,
    ) -> bool:
        """Accept one current B2 publication and evaluate at most one proposal."""

        if self._dry_run_policy is None:
            return False
        self._clear_dry_run_proposal()
        if (
            type(status) is not TargetLockMonitorStatus
            or (fact is not None and type(fact) is not TargetLockFact)
        ):
            self._invalidate_dry_run(BasicAttackDecisionReason.MALFORMED_FACTS)
            return False
        if (
            self._basic_attack_assist_policy is not None
            and self._automation is AutomationState.ENABLED
        ):
            publication_now_ns = self._dry_run_now()
            enabled_at_ns = self._assist_enabled_at_ns
            if (
                publication_now_ns is None
                or enabled_at_ns is None
                or publication_now_ns < enabled_at_ns
            ):
                self._invalidate_dry_run(BasicAttackDecisionReason.MALFORMED_FACTS)
                return False
            if (
                publication_now_ns - enabled_at_ns
                >= self._basic_attack_assist_policy.maximum_enabled_duration_ns
            ):
                self._reach_assist_bound(
                    BasicAttackDecisionReason.ENABLED_DURATION_REACHED
                )
                return True

        if fact is None:
            self._input_service.replace_authority(None)
            self._dry_run_target = None
            self._dry_run_foreground = None
            if status.state is TargetLockMonitorState.READING:
                return True
            if status.state is not TargetLockMonitorState.READING:
                self._dry_run_last_target_state = None
                now_ns = self._dry_run_now()
                if now_ns is not None:
                    self._dry_run_next_due_at_ns = (
                        None
                        if self._basic_attack_assist
                        else now_ns + self._dry_run_policy.decision_interval_ns
                    )
            reason = {
                TargetLockMonitorReason.FOREGROUND_MISMATCH: (
                    BasicAttackDecisionReason.FOREGROUND_MISMATCH
                ),
                TargetLockMonitorReason.FOREGROUND_UNAVAILABLE: (
                    BasicAttackDecisionReason.FOREGROUND_UNAVAILABLE
                ),
                TargetLockMonitorReason.FOREGROUND_ERROR: (
                    BasicAttackDecisionReason.FOREGROUND_ERROR
                ),
                TargetLockMonitorReason.IDENTITY_CHANGED: (
                    BasicAttackDecisionReason.SESSION_CHANGED
                ),
                TargetLockMonitorReason.PROCESS_EXIT: (
                    BasicAttackDecisionReason.SESSION_UNAVAILABLE
                ),
                TargetLockMonitorReason.EMERGENCY_STOP: (
                    BasicAttackDecisionReason.EMERGENCY_STOPPED
                ),
                TargetLockMonitorReason.QUIT: BasicAttackDecisionReason.SHUTDOWN,
                TargetLockMonitorReason.WINDOW_CLOSE: (
                    BasicAttackDecisionReason.SHUTDOWN
                ),
                TargetLockMonitorReason.SHUTDOWN: BasicAttackDecisionReason.SHUTDOWN,
            }.get(status.reason, BasicAttackDecisionReason.TARGET_UNAVAILABLE)
            self._dry_run_decision = self._no_basic_attack(reason)
            if status.state in {
                TargetLockMonitorState.STOPPING,
                TargetLockMonitorState.STOPPED,
            }:
                self._disable_dry_run_authority(reason)
            self._notify_dry_run_state()
            return True

        lower_bound = fact.foreground_checked_not_before_ns
        if (
            status.state is not TargetLockMonitorState.WAITING
            or fact.state not in {TargetLockFactState.PRESENT, TargetLockFactState.ABSENT}
            or type(lower_bound) is not int
            or lower_bound < 0
            or lower_bound > fact.observed_at_ns
        ):
            self._invalidate_dry_run(BasicAttackDecisionReason.MALFORMED_FACTS)
            return False
        if self._dry_run_session_generation is None:
            self._dry_run_session_generation = fact.session_generation
            self._dry_run_monitor_generation = fact.monitor_generation
            self._dry_run_monitor_ready = True
        elif (
            fact.session_generation != self._dry_run_session_generation
            or fact.monitor_generation != self._dry_run_monitor_generation
        ):
            self._invalidate_dry_run(BasicAttackDecisionReason.SESSION_CHANGED)
            return False

        now_ns = self._dry_run_now()
        if now_ns is None:
            self._invalidate_dry_run(BasicAttackDecisionReason.MALFORMED_FACTS)
            return False
        previous_state = self._dry_run_last_target_state
        self._dry_run_target = fact
        self._dry_run_foreground = ForegroundFact(
            ForegroundFactState.MATCHED,
            lower_bound,
            fact.session_generation,
            fact.monitor_generation,
        )
        self._dry_run_last_target_state = fact.state
        if fact.state is not TargetLockFactState.PRESENT:
            self._input_service.replace_authority(None)
            self._dry_run_next_due_at_ns = (
                None
                if self._basic_attack_assist
                else now_ns + self._dry_run_policy.decision_interval_ns
            )
        elif previous_state is not TargetLockFactState.PRESENT:
            self._input_service.replace_authority(None)
            self._dry_run_next_due_at_ns = (
                now_ns
                if self._basic_attack_assist
                and self._automation is AutomationState.ENABLED
                else now_ns + self._dry_run_policy.decision_interval_ns
            )
        self._try_setup_dry_run_hotkeys()
        self._evaluate_dry_run(now_ns)
        self._notify_dry_run_state()
        return True

    def dry_run_status(self) -> BasicAttackDryRunStatus:
        policy = self._dry_run_policy
        if policy is None:
            return BasicAttackDryRunStatus(
                False,
                False,
                self._automation,
                BasicAttackDecisionReason.POLICY_UNAVAILABLE,
                0,
                0,
                False,
            )
        proposal_available = False
        proposal = self._dry_run_proposal
        if proposal is not None:
            now_ns = self._dry_run_now()
            if now_ns is not None and now_ns <= proposal.expires_at_ns:
                proposal_available = True
            else:
                self._clear_dry_run_proposal()
        return BasicAttackDryRunStatus(
            True,
            self._dry_run_prerequisites,
            self._automation,
            self._dry_run_decision.reason,
            self._dry_run_proposal_count,
            policy.maximum_proposal_count,
            proposal_available,
        )

    def controlled_basic_attack_status(self) -> ControlledBasicAttackStatus:
        if not self._controlled_input_once:
            return ControlledBasicAttackStatus(
                False,
                False,
                self._automation,
                BasicAttackDecisionReason.POLICY_UNAVAILABLE,
                0,
                1,
                False,
            )
        current_available = self._current_controlled_action_available()
        return ControlledBasicAttackStatus(
            True,
            self._dry_run_prerequisites,
            self._automation,
            self._dry_run_decision.reason,
            self._dry_run_proposal_count,
            1,
            current_available,
        )

    def basic_attack_assist_status(self) -> BasicAttackAssistStatus:
        with self._assist_runtime_lock:
            return self._basic_attack_assist_status()

    def _basic_attack_assist_status(self) -> BasicAttackAssistStatus:
        policy = self._basic_attack_assist_policy
        if policy is None:
            return BasicAttackAssistStatus(
                requested=False,
                prerequisites_accepted=False,
                automation=self._automation,
                decision_reason=BasicAttackDecisionReason.POLICY_UNAVAILABLE,
                action_count=0,
                action_limit=1,
                action_interval_ms=0,
                enabled_duration_ceiling_seconds=0,
                current_action_available=False,
                action_executing=False,
                session_bound_active=False,
                session_bound_reached=False,
            )
        return BasicAttackAssistStatus(
            requested=True,
            prerequisites_accepted=self._dry_run_prerequisites,
            automation=self._automation,
            decision_reason=self._dry_run_decision.reason,
            action_count=self._dry_run_proposal_count,
            action_limit=policy.maximum_action_count,
            action_interval_ms=policy.action_interval_ns // 1_000_000,
            enabled_duration_ceiling_seconds=(
                policy.maximum_enabled_duration_ns // 1_000_000_000
            ),
            current_action_available=(
                self._current_controlled_action_available()
                and not self._assist_action_executing
            ),
            action_executing=self._assist_action_executing,
            session_bound_active=(
                self._automation is AutomationState.ENABLED
                and self._assist_enabled_at_ns is not None
                and not self._assist_bound_reached
            ),
            session_bound_reached=self._assist_bound_reached,
        )

    def _current_controlled_action_available(self) -> bool:
        target = self._dry_run_target
        foreground = self._dry_run_foreground
        now_ns = self._dry_run_now()
        return (
            self._automation is AutomationState.ENABLED
            and target is not None
            and target.state is TargetLockFactState.PRESENT
            and foreground is not None
            and foreground.state is ForegroundFactState.MATCHED
            and now_ns is not None
            and self._dry_run_policy is not None
            and now_ns >= target.observed_at_ns
            and now_ns - target.observed_at_ns
            <= self._dry_run_policy.decision_policy.target_maximum_age_ns
            and now_ns >= foreground.checked_at_ns
            and now_ns - foreground.checked_at_ns
            <= self._dry_run_policy.decision_policy.foreground_maximum_age_ns
            and self._input_service.available
        )

    def _try_setup_dry_run_hotkeys(self) -> bool:
        controller = self._dry_run_hotkeys
        if (
            controller is None
            or self._dry_run_hotkeys_ready
            or not self._dry_run_ui_ready
            or not self._dry_run_monitor_ready
        ):
            return False
        return controller.setup()

    def _dry_run_now(self) -> int | None:
        try:
            now_ns = self._dry_run_clock()
        except Exception:
            return None
        if type(now_ns) is not int or now_ns < 0:
            return None
        return now_ns

    def _evaluate_dry_run(self, now_ns: int) -> None:
        policy = self._dry_run_policy
        target = self._dry_run_target
        foreground = self._dry_run_foreground
        if policy is None or not self._dry_run_prerequisites:
            self._dry_run_decision = self._no_basic_attack(
                BasicAttackDecisionReason.DEPENDENCIES_UNAVAILABLE
            )
            return
        if self._assist_action_executing:
            self._dry_run_decision = self._no_basic_attack(
                BasicAttackDecisionReason.ACTION_EXECUTING
            )
            return
        assist_policy = self._basic_attack_assist_policy
        if (
            assist_policy is not None
            and self._automation is AutomationState.ENABLED
            and self._assist_enabled_at_ns is not None
        ):
            if now_ns < self._assist_enabled_at_ns:
                self._invalidate_dry_run(BasicAttackDecisionReason.MALFORMED_FACTS)
                return
            if (
                now_ns - self._assist_enabled_at_ns
                >= assist_policy.maximum_enabled_duration_ns
            ):
                self._reach_assist_bound(
                    BasicAttackDecisionReason.ENABLED_DURATION_REACHED
                )
                return
        if (
            self._dry_run_limit_reached
            or self._dry_run_proposal_count >= policy.maximum_proposal_count
        ):
            if assist_policy is not None:
                self._reach_assist_bound(BasicAttackDecisionReason.ACTION_CEILING_REACHED)
                return
            self._dry_run_limit_reached = True
            if self._automation is AutomationState.ENABLED:
                self._dry_run_automation_generation += 1
            self._automation = AutomationState.DISABLED
            self._dry_run_next_due_at_ns = None
            self._dry_run_decision = self._no_basic_attack(
                BasicAttackDecisionReason.PROPOSAL_LIMIT_REACHED
            )
            return
        if target is None or foreground is None:
            self._dry_run_decision = self._no_basic_attack(
                BasicAttackDecisionReason.TARGET_UNAVAILABLE
            )
            return
        next_due_at_ns = self._dry_run_next_due_at_ns
        if next_due_at_ns is None:
            if assist_policy is not None:
                next_due_at_ns = now_ns
                if target.state is TargetLockFactState.PRESENT:
                    self._dry_run_next_due_at_ns = next_due_at_ns
            else:
                next_due_at_ns = now_ns + policy.decision_interval_ns
                self._dry_run_next_due_at_ns = next_due_at_ns
        cadence_state = (
            CadenceFactState.DUE
            if now_ns >= next_due_at_ns
            else CadenceFactState.NOT_DUE
        )
        self._dry_run_attempt_generation += 1
        context = BasicAttackDecisionContext(
            now_ns,
            AutomationControlFact(
                self._automation,
                AutomationRequest.NONE,
                self._dry_run_automation_generation,
                self._dry_run_emergency_generation,
                self._dry_run_quit_requested,
            ),
            policy.decision_policy,
            SafetySessionFact(
                SafetySessionFactState.ACCEPTED,
                self._dry_run_automation_generation,
                target.session_generation,
                target.monitor_generation,
                self._dry_run_hotkey_generation,
                self._dry_run_emergency_generation,
                self._dry_run_input_generation,
            ),
            target,
            foreground,
            CadenceState(
                cadence_state,
                now_ns,
                next_due_at_ns,
                policy.decision_policy.policy_generation,
                self._dry_run_attempt_generation,
            ),
        )
        decision = self.decide_basic_attack(context)
        self._dry_run_decision = decision
        if decision.status is not BasicAttackDecisionStatus.PROPOSED:
            if (
                assist_policy is not None
                and decision.reason
                not in {
                    BasicAttackDecisionReason.CADENCE_NOT_DUE,
                    BasicAttackDecisionReason.ACTION_EXECUTING,
                }
            ):
                self._dry_run_next_due_at_ns = None
                self._input_service.replace_authority(None)
            return
        if decision.proposal is None:
            self._invalidate_dry_run(BasicAttackDecisionReason.MALFORMED_FACTS)
            return
        self._dry_run_proposal = decision.proposal
        if self._controlled_input_enabled:
            self._deliver_controlled_basic_attack(decision.proposal, target, foreground)
            return
        self._dry_run_proposal_count += 1
        self._dry_run_next_due_at_ns = now_ns + policy.decision_interval_ns
        self._last_event = "Would perform BASIC_ATTACK — dry run only; no game input."

    def _deliver_controlled_basic_attack(
        self,
        proposal: BasicAttackProposal,
        target: TargetLockFact,
        foreground: ForegroundFact,
    ) -> None:
        policy = self._dry_run_policy
        if policy is None or type(self._input_service) is not ControlledBasicAttackInputService:
            self._controlled_input_refused(BasicAttackDecisionReason.INPUT_REFUSED)
            return
        if self._assist_action_executing:
            self._clear_dry_run_proposal()
            return
        authority = ControlledInputAuthority(
            proposal,
            target.state,
            target.observed_at_ns,
            policy.decision_policy.target_maximum_age_ns,
            foreground.state,
            foreground.checked_at_ns,
            policy.decision_policy.foreground_maximum_age_ns,
        )
        if self._input_service.replace_authority(authority) is not True:
            if self._basic_attack_assist:
                self._pause_basic_attack_assist(BasicAttackDecisionReason.INPUT_REFUSED)
            else:
                self._controlled_input_refused(BasicAttackDecisionReason.INPUT_REFUSED)
            return
        self._assist_action_executing = True
        self._dry_run_decision = self._no_basic_attack(
            BasicAttackDecisionReason.ACTION_EXECUTING
        )
        self._notify_dry_run_state()
        try:
            result = self._input_service.send(ControlledInputRequest(proposal))
        except Exception:
            result = None
        finally:
            self._input_service.replace_authority(None)
            self._assist_action_executing = False
        if result is None:
            handler = self._controlled_input_failure_handler
            self._controlled_input_refused(
                BasicAttackDecisionReason.INPUT_DELIVERY_FAILED
            )
            self.emergency_stop()
            if handler is not None:
                handler()
            return
        if result.delivered:
            if self._basic_attack_assist:
                self._dry_run_proposal_count += 1
                self._dry_run_input_generation += 1
                self._clear_dry_run_proposal()
                completed_at_ns = self._dry_run_now()
                if completed_at_ns is None:
                    handler = self._controlled_input_failure_handler
                    self._controlled_input_refused(
                        BasicAttackDecisionReason.INPUT_DELIVERY_FAILED
                    )
                    if handler is not None:
                        handler()
                    return
                assist_policy = self._basic_attack_assist_policy
                assert assist_policy is not None
                if self._dry_run_proposal_count >= assist_policy.maximum_action_count:
                    self._reach_assist_bound(
                        BasicAttackDecisionReason.ACTION_CEILING_REACHED
                    )
                    return
                enabled_at_ns = self._assist_enabled_at_ns
                if (
                    enabled_at_ns is None
                    or completed_at_ns < enabled_at_ns
                    or completed_at_ns - enabled_at_ns
                    >= assist_policy.maximum_enabled_duration_ns
                ):
                    self._reach_assist_bound(
                        BasicAttackDecisionReason.ENABLED_DURATION_REACHED
                    )
                    return
                generation_interval_ns = self._assist_generation_interval_ns
                if type(generation_interval_ns) is not int:
                    handler = self._controlled_input_failure_handler
                    self._controlled_input_refused(
                        BasicAttackDecisionReason.INPUT_DELIVERY_FAILED
                    )
                    if handler is not None:
                        handler()
                    return
                self._dry_run_next_due_at_ns = (
                    completed_at_ns + generation_interval_ns
                )
                self._dry_run_decision = self._no_basic_attack(
                    BasicAttackDecisionReason.BASIC_ATTACK_DELIVERED
                )
                self._last_event = (
                    "One bounded BASIC_ATTACK action was accepted; the next "
                    "opportunity is scheduled from completion."
                )
                self._notify_dry_run_state()
                return
            self._dry_run_proposal_count = 1
            self._dry_run_limit_reached = True
            self._dry_run_automation_generation += 1
            self._dry_run_input_generation += 1
            self._automation = AutomationState.DISABLED
            self._dry_run_next_due_at_ns = None
            self._clear_dry_run_proposal()
            self._dry_run_decision = self._no_basic_attack(
                BasicAttackDecisionReason.BASIC_ATTACK_DELIVERED
            )
            self._last_event = (
                "One controlled BASIC_ATTACK click was delivered; input authority "
                "and automation are now disabled for this launch."
            )
            return
        reason = (
            BasicAttackDecisionReason.INPUT_DELIVERY_FAILED
            if result.emergency_shutdown_required
            else BasicAttackDecisionReason.INPUT_REFUSED
        )
        if self._basic_attack_assist and not result.emergency_shutdown_required:
            self._pause_basic_attack_assist(reason)
        else:
            self._controlled_input_refused(reason)
        if result.emergency_shutdown_required:
            handler = self._controlled_input_failure_handler
            self.emergency_stop()
            self._dry_run_decision = self._no_basic_attack(
                BasicAttackDecisionReason.INPUT_DELIVERY_FAILED
            )
            self._last_event = (
                "Controlled BASIC_ATTACK native delivery failed; emergency "
                "shutdown was requested."
            )
            self._notify_dry_run_state()
            if handler is not None:
                handler()

    def _pause_basic_attack_assist(self, reason: BasicAttackDecisionReason) -> None:
        self._input_service.replace_authority(None)
        self._clear_dry_run_proposal()
        self._dry_run_target = None
        self._dry_run_foreground = None
        self._dry_run_last_target_state = None
        self._dry_run_next_due_at_ns = None
        self._dry_run_decision = self._no_basic_attack(reason)
        self._last_event = (
            "BASIC_ATTACK assist paused; one fresh complete observation is required."
        )
        self._notify_dry_run_state()

    def _reach_assist_bound(self, reason: BasicAttackDecisionReason) -> None:
        if self._automation is AutomationState.ENABLED:
            self._dry_run_automation_generation += 1
        self._automation = AutomationState.DISABLED
        self._assist_enabled_at_ns = None
        self._assist_generation_interval_ns = None
        self._assist_action_executing = False
        self._assist_bound_reached = True
        self._dry_run_next_due_at_ns = None
        self._clear_dry_run_proposal()
        self._input_service.replace_authority(None)
        self._dry_run_decision = self._no_basic_attack(reason)
        self._last_event = (
            "BASIC_ATTACK assist reached its approved F8-generation bound and "
            "disabled automation."
        )
        self._notify_dry_run_state()

    def _controlled_input_refused(self, reason: BasicAttackDecisionReason) -> None:
        self._input_service.emergency_stop()
        if self._automation is AutomationState.ENABLED:
            self._dry_run_automation_generation += 1
        self._automation = AutomationState.DISABLED
        self._assist_enabled_at_ns = None
        self._assist_generation_interval_ns = None
        self._assist_action_executing = False
        self._dry_run_prerequisites = False
        self._dry_run_monitor_ready = False
        self._dry_run_next_due_at_ns = None
        self._clear_dry_run_proposal()
        self._dry_run_decision = self._no_basic_attack(reason)
        self._last_event = "Controlled BASIC_ATTACK refused; no further send is authorized."

    def _clear_dry_run_proposal(self) -> None:
        self._dry_run_proposal = None

    def _disable_dry_run_authority(self, reason: BasicAttackDecisionReason) -> None:
        if self._automation is AutomationState.ENABLED:
            self._dry_run_automation_generation += 1
        self._automation = AutomationState.DISABLED
        self._assist_enabled_at_ns = None
        self._assist_generation_interval_ns = None
        self._assist_action_executing = False
        self._dry_run_prerequisites = False
        self._dry_run_monitor_ready = False
        self._dry_run_next_due_at_ns = None
        self._clear_dry_run_proposal()
        self._input_service.replace_authority(None)
        self._dry_run_decision = self._no_basic_attack(reason)

    def _invalidate_dry_run(self, reason: BasicAttackDecisionReason) -> None:
        self._disable_dry_run_authority(reason)
        self._last_event = "Dry-run authority changed or became malformed; proposals stopped."
        self._notify_dry_run_state()

    def _notify_dry_run_state(self) -> None:
        for listener in tuple(self._dry_run_listeners):
            try:
                listener()
            except Exception:
                continue

    def snapshot(self) -> EngineSnapshot:
        global_hotkeys = (
            self._dry_run_hotkeys.result()
            if self._dry_run_hotkeys is not None
            else (
                self._global_hotkeys.result()
                if self._global_hotkeys is not None
                else self._global_hotkey_failure or GlobalHotkeyResult.not_requested()
            )
        )
        return EngineSnapshot(
            mode=(
                (
                    "BASIC_ATTACK ASSIST — FOREGROUND ONLY"
                    if self._basic_attack_assist
                    else (
                        "ONE ACTION" if self._controlled_input_once else "DRY RUN"
                    )
                )
                if self._dry_run_policy is not None
                else self.MODE
            ),
            automation=self._automation,
            memory=self._memory_service.status(),
            input_available=self._input_service.available,
            allowed_inputs=tuple(sorted(self._input_service.allowed_actions)),
            hotkey_scope=(
                (
                    "Global F9/F10/F8 for this explicit foreground assist invocation"
                    if self._basic_attack_assist
                    else (
                        "Global F9/F10/F8 for this explicit one-action invocation"
                        if self._controlled_input_once
                        else "Global F9/F10/F8 for this explicit dry-run invocation"
                    )
                )
                if self._dry_run_policy is not None
                else (
                    "Global F9/F10/F7 requested for this one-shot invocation"
                    if global_hotkeys.registration
                    is not GlobalHotkeyRegistrationState.NOT_REQUESTED
                    else (
                        "Application window only; F9/F10 may be unavailable while "
                        "DragonSword has foreground focus"
                    )
                )
            ),
            global_hotkeys=global_hotkeys,
            last_event=self._last_event,
        )

    def request_automation_toggle(self) -> bool:
        with self._assist_runtime_lock:
            return self._request_automation_toggle()

    def _request_automation_toggle(self) -> bool:
        """Refuse F8 until validated services make automation possible."""

        if self._dry_run_policy is not None:
            if (
                not self._dry_run_prerequisites
                or self._dry_run_limit_reached
                or self._dry_run_quit_requested
                or self._shutdown
            ):
                self._clear_dry_run_proposal()
                self._last_event = "F8 refused: dry-run prerequisites are unavailable."
                self._notify_dry_run_state()
                return False
            was_enabled = self._automation is AutomationState.ENABLED
            transition = self.reduce_automation(
                AutomationControlFact(
                    self._automation,
                    AutomationRequest.TOGGLE,
                    self._dry_run_automation_generation,
                    self._dry_run_emergency_generation,
                    False,
                ),
                prerequisites_accepted=True,
            )
            if transition.automation_state not in {
                AutomationState.ENABLED,
                AutomationState.DISABLED,
            }:
                self._invalidate_dry_run(BasicAttackDecisionReason.MALFORMED_FACTS)
                return False
            self._automation = transition.automation_state
            self._dry_run_automation_generation = transition.automation_generation
            self._dry_run_emergency_generation = transition.emergency_generation
            self._clear_dry_run_proposal()
            self._input_service.replace_authority(None)
            now_ns = self._dry_run_now()
            if now_ns is None:
                self._invalidate_dry_run(BasicAttackDecisionReason.MALFORMED_FACTS)
                return False
            if self._basic_attack_assist:
                if not was_enabled and self._automation is AutomationState.ENABLED:
                    self._dry_run_proposal_count = 0
                    self._assist_bound_reached = False
                    self._assist_enabled_at_ns = now_ns
                    assert self._basic_attack_assist_policy is not None
                    self._assist_generation_interval_ns = (
                        self._basic_attack_assist_policy.action_interval_ns
                    )
                elif self._automation is AutomationState.DISABLED:
                    self._assist_enabled_at_ns = None
                    self._assist_generation_interval_ns = None
            self._dry_run_next_due_at_ns = (
                (
                    now_ns
                    if self._basic_attack_assist
                    and self._dry_run_target is not None
                    and self._dry_run_target.state is TargetLockFactState.PRESENT
                    else now_ns + self._dry_run_policy.decision_interval_ns
                )
                if self._automation is AutomationState.ENABLED
                else None
            )
            if self._automation is AutomationState.ENABLED:
                self._evaluate_dry_run(now_ns)
                self._last_event = (
                    (
                        "F8 armed one-action input; a fresh target-present decision "
                        "and final foreground check remain required."
                        if self._controlled_input_once
                        else (
                            "F8 enabled bounded foreground BASIC_ATTACK assist; "
                            "fresh target-present evidence controls the immediate first action."
                            if self._basic_attack_assist
                            else "F8 enabled proposal-only dry run; no game input is available."
                        )
                    )
                )
            else:
                self._dry_run_decision = self._no_basic_attack(
                    BasicAttackDecisionReason.AUTOMATION_DISABLED
                )
                self._last_event = (
                    "F8 disabled and revoked controlled input immediately."
                    if self._controlled_input_enabled
                    else "F8 disabled proposal-only dry run immediately."
                )
            self._notify_dry_run_state()
            return True
        self._automation = AutomationState.UNAVAILABLE
        self._last_event = (
            "F8 refused: live input and exact-build game state are unavailable."
        )
        return False

    def emergency_stop(self) -> None:
        with self._assist_runtime_lock:
            self._emergency_stop()

    def _emergency_stop(self) -> None:
        if self._dry_run_policy is not None:
            self._input_service.emergency_stop()
            if not self._dry_run_quit_requested:
                transition = self.reduce_automation(
                    AutomationControlFact(
                        self._automation,
                        AutomationRequest.EMERGENCY_STOP,
                        self._dry_run_automation_generation,
                        self._dry_run_emergency_generation,
                        False,
                    ),
                    prerequisites_accepted=self._dry_run_prerequisites,
                )
                self._dry_run_automation_generation = transition.automation_generation
                self._dry_run_emergency_generation = transition.emergency_generation
                self._dry_run_decision = self._no_basic_attack(
                    BasicAttackDecisionReason.EMERGENCY_STOPPED
                )
            self._automation = AutomationState.DISABLED
            self._assist_enabled_at_ns = None
            self._assist_generation_interval_ns = None
            self._assist_action_executing = False
            self._dry_run_prerequisites = False
            self._dry_run_monitor_ready = False
            self._dry_run_next_due_at_ns = None
            self._clear_dry_run_proposal()
            self._last_event = (
                (
                    "F9 revoked controlled input before monitor cleanup."
                    if self._controlled_input_enabled
                    else "F9 emergency stop invalidated dry-run proposal authority; "
                    "no input occurred."
                )
            )
            self._notify_dry_run_state()
            return
        self._automation = AutomationState.DISABLED
        self._assist_enabled_at_ns = None
        self._assist_generation_interval_ns = None
        self._assist_action_executing = False
        self._memory_service.cancel_armed_inactive_combo()
        self._input_service.emergency_stop()
        self._last_event = "F9 emergency stop applied; automation is disabled."

    def request_quit(self) -> bool:
        with self._assist_runtime_lock:
            return self._request_quit()

    def _request_quit(self) -> bool:
        """Invalidate dry-run authority before orderly application cleanup."""

        if self._dry_run_policy is None or self._dry_run_quit_requested:
            return False
        self._input_service.emergency_stop()
        transition = self.reduce_automation(
            AutomationControlFact(
                self._automation,
                AutomationRequest.QUIT,
                self._dry_run_automation_generation,
                self._dry_run_emergency_generation,
                False,
            ),
            prerequisites_accepted=self._dry_run_prerequisites,
        )
        self._dry_run_quit_requested = True
        self._dry_run_automation_generation = transition.automation_generation
        self._automation = AutomationState.DISABLED
        self._assist_enabled_at_ns = None
        self._assist_generation_interval_ns = None
        self._assist_action_executing = False
        self._dry_run_prerequisites = False
        self._dry_run_monitor_ready = False
        self._dry_run_next_due_at_ns = None
        self._clear_dry_run_proposal()
        self._dry_run_decision = self._no_basic_attack(
            BasicAttackDecisionReason.SHUTDOWN
        )
        self._last_event = (
            "F10 revoked controlled input before orderly shutdown."
            if self._controlled_input_enabled
            else "F10 requested orderly dry-run shutdown; no input occurred."
        )
        self._notify_dry_run_state()
        return True

    def armed_ui_ready(self) -> None:
        self._memory_service.armed_ui_ready()

    def global_hotkey_ui_ready(self) -> bool:
        if self._global_hotkeys is None:
            return False
        return self._global_hotkeys.setup()

    def arm_inactive_combo(self) -> bool:
        accepted = self._memory_service.arm_inactive_combo()
        if accepted:
            self._last_event = (
                "One Arm request accepted; the fixed two-second countdown is active."
            )
        return accepted

    def request_global_inactive_combo(self) -> bool:
        accepted = self._memory_service.global_arm_inactive_combo()
        if accepted:
            self._last_event = (
                "One global F7 request was accepted; the fixed two-second "
                "countdown is active."
            )
        return accepted

    def global_hotkey_registration_ready(self) -> bool:
        return self._memory_service.global_hotkey_registration_ready()

    def global_hotkey_refused(self, *, error: bool) -> None:
        if self._global_hotkeys is None:
            self._global_hotkey_failure = GlobalHotkeyResult(
                (
                    GlobalHotkeyRegistrationState.ERROR
                    if error
                    else GlobalHotkeyRegistrationState.REFUSED
                ),
                (
                    GlobalHotkeyReason.REGISTRATION_ERROR
                    if error
                    else GlobalHotkeyReason.REGISTRATION_REFUSED
                ),
                GlobalHotkeyTriggerState.REFUSED,
                GlobalHotkeyReason.TRIGGER_REFUSED,
            )
        self._memory_service.refuse_global_hotkeys(error=error)

    def attach_global_hotkeys(
        self, controller: GlobalObservationHotkeyController
    ) -> None:
        if self._global_hotkeys is not None:
            raise RuntimeError("A global-hotkey generation is already attached.")
        self._global_hotkey_failure = None
        self._global_hotkeys = controller
        self._memory_service.add_armed_terminal_listener(controller.cleanup)

    def cancel_armed_inactive_combo(self) -> bool:
        cancelled = self._memory_service.cancel_armed_inactive_combo()
        if cancelled:
            self._last_event = (
                "The armed inactive-slot invocation was cancelled; no later "
                "callback may access the process."
            )
        return cancelled

    def add_armed_state_listener(self, listener: Callable[[], None]) -> None:
        self._memory_service.add_armed_state_listener(listener)

    def add_global_hotkey_listener(self, listener: Callable[[], None]) -> None:
        if self._global_hotkeys is not None:
            self._global_hotkeys.add_state_listener(listener)

    def _armed_state_changed(self) -> None:
        armed = self._memory_service.status().armed_inactive_combo
        events = {
            ArmedInactiveComboState.READY: (
                "Armed inactive-slot observation is ready for one global F7 request."
                if self._global_hotkeys is not None
                else "Armed inactive-slot observation is ready for one Arm request."
            ),
            ArmedInactiveComboState.COUNTDOWN: (
                "The fixed two-second countdown is active; return DragonSword "
                "to the foreground now."
            ),
            ArmedInactiveComboState.RUNNING: (
                "The single armed diagnostic transaction is running."
            ),
            ArmedInactiveComboState.COMPLETED: (
                "One foreground-gated inactive-slot observation completed; "
                "the values remain uninterpreted."
            ),
            ArmedInactiveComboState.REFUSED: (
                "The armed inactive-slot observation was refused and is terminal."
            ),
            ArmedInactiveComboState.CANCELLED: (
                "The armed inactive-slot observation was cancelled and is terminal."
            ),
            ArmedInactiveComboState.EXPIRED: (
                "The 60-second readiness window expired without an observation."
            ),
            ArmedInactiveComboState.ERROR: (
                "The armed inactive-slot observation ended safely with an error."
            ),
        }
        event = events.get(armed.state)
        if event is not None:
            self._last_event = event

    def shutdown(self) -> bool:
        with self._assist_runtime_lock:
            return self._shutdown_engine()

    def _shutdown_engine(self) -> bool:
        if self._shutdown_result is not None:
            return self._shutdown_result
        if self._shutdown:
            return False
        self._shutdown = True
        cleanup_ok = True
        try:
            self.emergency_stop()
        except Exception:
            cleanup_ok = False
        if self._dry_run_hotkeys is not None:
            try:
                cleanup_ok = (
                    self._dry_run_hotkeys.cleanup() is True
                ) and cleanup_ok
            except Exception:
                cleanup_ok = False
        if self._global_hotkeys is not None:
            try:
                cleanup_ok = (
                    self._global_hotkeys.cleanup() is True
                ) and cleanup_ok
            except Exception:
                cleanup_ok = False
        try:
            cleanup_ok = (self._memory_service.close() is True) and cleanup_ok
        except Exception:
            cleanup_ok = False
        try:
            self._input_service.close()
        except Exception:
            cleanup_ok = False
        self._shutdown_result = cleanup_ok
        return cleanup_ok
