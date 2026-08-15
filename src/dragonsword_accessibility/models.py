"""Typed, immutable status shared by the engine, services, and UI."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class InterfaceTextScale(int, Enum):
    DEFAULT = 100
    LARGE = 125
    EXTRA_LARGE = 150


class InterfaceColorScheme(str, Enum):
    SYSTEM = "system"
    HIGH_CONTRAST_DARK = "high_contrast_dark"


@dataclass(frozen=True)
class InterfacePreferences:
    text_scale: InterfaceTextScale = InterfaceTextScale.DEFAULT
    color_scheme: InterfaceColorScheme = InterfaceColorScheme.SYSTEM

    def __post_init__(self) -> None:
        if not isinstance(self.text_scale, InterfaceTextScale):
            raise TypeError("text_scale must be an InterfaceTextScale")
        if not isinstance(self.color_scheme, InterfaceColorScheme):
            raise TypeError("color_scheme must be an InterfaceColorScheme")


class ConfigurationStatus(str, Enum):
    DEFAULTS_MISSING = "Defaults used because no settings file exists"
    LOADED = "Saved settings loaded"
    DEFAULTS_INVALID = "Stored settings refused; defaults used"
    SAVED = "Settings saved"
    SAVE_FAILED_PRESERVED = "Save failed; previous settings preserved"


@dataclass(frozen=True)
class ConfigurationResult:
    preferences: InterfacePreferences
    status: ConfigurationStatus


class BuildValidationState(str, Enum):
    NOT_CONNECTED = "Not connected"
    VALIDATING = "Validating"
    VALIDATED = "Validated"
    REFUSED = "Refused"
    ERROR = "Error"


class ReadPathVerificationState(str, Enum):
    NOT_REQUESTED = "Not requested"
    VERIFIED = "Verified"
    REFUSED = "Refused"
    ERROR = "Error"


class ActiveSlotObservationState(str, Enum):
    NOT_REQUESTED = "Not requested"
    CONFIRMED = "Confirmed"
    UNAVAILABLE = "Unavailable"
    REFUSED = "Refused"
    ERROR = "Error"


class TargetLockObservationState(str, Enum):
    NOT_REQUESTED = "Not requested"
    OBSERVED = "Observed"
    UNAVAILABLE = "Unavailable"
    REFUSED = "Refused"
    ERROR = "Error"


class TargetLockObservationReason(str, Enum):
    NOT_REQUESTED = "NOT_REQUESTED"
    TARGET_PRESENT = "TARGET_PRESENT"
    TARGET_ABSENT = "TARGET_ABSENT"
    ACTIVE_PREREQUISITE_CHANGED = "ACTIVE_PREREQUISITE_CHANGED"
    TARGET_EVIDENCE_CHANGED = "TARGET_EVIDENCE_CHANGED"
    OBSERVATION_UNAVAILABLE = "OBSERVATION_UNAVAILABLE"
    PARTIAL_READ = "PARTIAL_READ"
    POINTER_OR_COMPONENT_UNAVAILABLE = "POINTER_OR_COMPONENT_UNAVAILABLE"
    PREREQUISITE_REFUSED = "PREREQUISITE_REFUSED"
    READER_REFUSED = "READER_REFUSED"
    BUILD_OR_PROFILE_REFUSED = "BUILD_OR_PROFILE_REFUSED"
    BACKEND_ERROR = "BACKEND_ERROR"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"


_TARGET_LOCK_REASON_UNSET = object()


class ComboVerifierStatus(str, Enum):
    NOT_REQUESTED = "Not requested"
    CONFIRMED = "Confirmed"
    DIFFERENT = "Different"
    UNAVAILABLE = "Unavailable"
    REFUSED = "Refused"
    ERROR = "Error"


class ComboClassRelation(str, Enum):
    EXPECTED = "Expected"
    DIFFERENT = "Different"
    UNAVAILABLE = "Unavailable"


class ComboOwnershipRelation(str, Enum):
    ACTIVE_MEMBER = "Active member"
    DIFFERENT = "Different"
    UNAVAILABLE = "Unavailable"


class ComboGeometryState(str, Enum):
    VALIDATED = "Validated"
    NON_DISCRIMINATING = "Non-discriminating"
    UNAVAILABLE = "Unavailable"


class ComboSampleStability(str, Enum):
    STABLE = "Stable"
    CHANGED = "Changed"
    NOT_OBSERVED = "Not observed"


class ComboSampleChange(str, Enum):
    ACTIVE_PARTY_CHANGED = "ACTIVE_PARTY_CHANGED"
    COMPONENT_CHANGED = "COMPONENT_CHANGED"
    OWNERSHIP_CHANGED = "OWNERSHIP_CHANGED"
    CLASS_POINTER_CHANGED = "CLASS_POINTER_CHANGED"
    CLASS_FNAME_CHANGED = "CLASS_FNAME_CHANGED"
    FNAME_ENTRY_CHANGED = "FNAME_ENTRY_CHANGED"
    POOL_STATE_CHANGED = "POOL_STATE_CHANGED"
    MULTIPLE_CHANGED = "MULTIPLE_CHANGED"
    UNKNOWN = "UNKNOWN"


class ComboVerifierReason(str, Enum):
    NOT_REQUESTED = "Explicit combo-component verification was not requested"
    PREREQUISITE_REQUIRED = "Every explicit verifier prerequisite is required"
    BUILD_NOT_VALIDATED = "Exact build validation was not accepted"
    READ_PATH_NOT_VERIFIED = "The production read path was not verified"
    HANDLE_UNAVAILABLE = "The validated process handle is unavailable"
    MODULE_BASE_UNAVAILABLE = "The validated module base is unavailable"
    ACTIVE_PROFILE_MISMATCH = "The active profile does not match the build"
    COMBO_PROFILE_MISMATCH = "The combo profile does not match the build"
    ACTIVE_EVIDENCE_UNAVAILABLE = "Active-party evidence was unavailable"
    POINTER_UNAVAILABLE = "A required pointer was unavailable"
    OWNERSHIP_DIFFERENT = "The immediate owner was not the active member"
    FNAME_INDEX_INVALID = "The class FName index was invalid"
    FNAME_NUMBER_NONZERO = "The class FName number was not zero"
    GEOMETRY_NON_DISCRIMINATING = "The candidate FName geometry was not discriminating"
    ALLOCATOR_STATE_INVALID = "The FName allocator state was invalid"
    BLOCK_SENTINEL_INVALID = "The FName block sentinel was invalid"
    BLOCK_POINTER_INVALID = "A required FName block pointer was invalid"
    ENTRY_RANGE_INVALID = "The FName entry range was invalid"
    ENTRY_HEADER_INVALID = "The FName entry header was invalid"
    ENTRY_WIDE = "Wide FName entries are unsupported"
    ENTRY_LENGTH_DIFFERENT = "The FName entry length did not match the expected class"
    PAYLOAD_INVALID = "The FName payload was not an exact ASCII identifier"
    READ_INCOMPLETE = "A required verifier read was incomplete"
    READ_REFUSED = "The bounded reader refused a verifier read"
    READ_CEILING = "The verifier read ceiling would be exceeded"
    ARITHMETIC_INVALID = "A verifier address could not be derived safely"
    BACKEND_FAILURE = "The read-only backend could not complete verification"
    SAMPLES_CHANGED = "The two complete verifier samples changed"
    EXPECTED_CLASS = "The expected class and active owner were stable"
    DIFFERENT_CLASS = "A stable class differed from the expected class"
    UNEXPECTED_FAILURE = "Unexpected combo-component verifier failure"


class ComboSignalCandidateStatus(str, Enum):
    NOT_REQUESTED = "Not requested"
    OBSERVED = "Observed"
    UNAVAILABLE = "Unavailable"
    REFUSED = "Refused"
    ERROR = "Error"


class ComboSignalCandidateReason(str, Enum):
    NOT_REQUESTED = "Explicit combo-signal candidate observation was not requested"
    PREREQUISITE_REQUIRED = "Every explicit candidate-observation prerequisite is required"
    PREREQUISITE_FAILED = "A required build, read-path, or profile prerequisite failed"
    SIGNAL_PROFILE_MISMATCH = "The signal-candidate profile does not match the build"
    ACTIVE_EVIDENCE_UNAVAILABLE = "Active-party evidence was unavailable"
    COMPONENT_PROOF_FAILED = "The complete active combo-component proof failed"
    COMPONENT_PROOF_INCOMPLETE = "A required component-proof read was incomplete"
    CANDIDATE_READ_INCOMPLETE = "The adjacent candidate read was incomplete"
    CANDIDATE_READ_REFUSED = "The bounded reader refused the adjacent candidate read"
    AUTHORITATIVE_EVIDENCE_CHANGED = "Authoritative component evidence changed between samples"
    CANDIDATES_CHANGED = "One or both candidate values changed between samples"
    READ_CEILING = "The candidate transaction read ceiling would be exceeded"
    ARITHMETIC_INVALID = "A candidate address could not be derived safely"
    BACKEND_FAILURE = "The read-only backend could not complete the candidate transaction"
    UNEXPECTED_FAILURE = "Unexpected combo-signal candidate observation failure"
    STABLE_UNINTERPRETED_CANDIDATES = "Two stable uninterpreted candidate values were observed"


class InactiveComboSignalCandidateStatus(str, Enum):
    NOT_REQUESTED = "Not requested"
    OBSERVED = "Observed"
    UNAVAILABLE = "Unavailable"
    REFUSED = "Refused"
    ERROR = "Error"


class ComboCorrelationStatus(str, Enum):
    NOT_REQUESTED = "Not requested"
    MATCHED = "Matched"
    NOT_MATCHED = "Not matched"
    CHANGED = "Changed"
    UNAVAILABLE = "Unavailable"
    REFUSED = "Refused"
    ERROR = "Error"


class ComboCorrelationScope(str, Enum):
    NOT_OBSERVED = "Not observed"
    ACTIVE_COMPONENT = "Active component"
    SELECTED_INACTIVE = "Selected inactive component"


class ComboCorrelationReason(str, Enum):
    NOT_REQUESTED = "Explicit categorical combo correlation was not requested"
    PREREQUISITE_REQUIRED = (
        "The explicit correlation profile and one observation scope are required"
    )
    PROFILE_INVALID = "The metadata-only correlation profile was refused"
    BUILD_NOT_VALIDATED = "An exact executable digest was not accepted"
    PROFILE_BUILD_MISMATCH = (
        "The correlation catalog does not match the validated build"
    )
    EXACTLY_ONE_SCOPE_REQUIRED = "Exactly one candidate observation scope is required"
    OBSERVATION_REFUSED = "A candidate observation prerequisite was refused"
    OBSERVATION_CHANGED = "Candidate or authoritative evidence changed between samples"
    STABLE_PAIR_UNAVAILABLE = "No stable candidate pair was accepted for this scope"
    OBSERVATION_ERROR = "The candidate observation could not complete safely"
    STABLE_PAIR_IN_CATALOG = (
        "The stable pair belongs to the historical catalog for this scope"
    )
    STABLE_PAIR_NOT_IN_CATALOG = (
        "The stable pair does not belong to the historical catalog for this scope"
    )


class ArmedInactiveComboState(str, Enum):
    NOT_REQUESTED = "Not requested"
    VALIDATING = "Validating"
    READY = "Ready"
    COUNTDOWN = "Countdown"
    RUNNING = "Running"
    COMPLETED = "Completed"
    REFUSED = "Refused"
    CANCELLED = "Cancelled"
    EXPIRED = "Expired"
    ERROR = "Error"


class ArmedInactiveComboReason(str, Enum):
    NOT_REQUESTED = "Explicit armed inactive-slot observation was not requested"
    VALIDATING = "Metadata and exact process identity are being validated"
    READY = "Validated handle is ready for one arm request"
    COUNTDOWN = "One arm request was accepted for the fixed countdown"
    RUNNING = "The single bounded observation transaction is running"
    COMPLETED = "One foreground-gated uninterpreted observation completed"
    PREREQUISITE_REQUIRED = "Every explicit armed-mode prerequisite is required"
    PROFILE_INVALID = "A required metadata-only profile was refused"
    BUILD_REFUSED = "Exact build validation was refused"
    BUILD_ERROR = "Exact build validation could not complete safely"
    TIMER_EARLY = "The countdown timer was delivered before its deadline"
    TIMER_LATE = "The countdown timer exceeded its delivery-lateness ceiling"
    IDENTITY_CHANGED = "The retained exact process identity could not be revalidated"
    FOREGROUND_PRECHECK_FAILED = "The foreground process did not pass the pre-check"
    CUE_FAILED = "The one-shot audible cue could not be emitted"
    READ_PATH_FAILED = "The deferred PE read-path verification failed"
    OBSERVATION_FAILED = "The inactive-slot observation did not produce accepted values"
    FOREGROUND_POSTCHECK_FAILED = "The foreground process did not pass the post-check"
    TRANSACTION_EXPIRED = "The PE-plus-observation transaction exceeded its duration ceiling"
    CANCELLED = "The one-shot armed observation was cancelled"
    EXPIRED = "The validated-handle readiness window expired"
    UNEXPECTED_FAILURE = "The armed observation could not complete safely"


class GlobalHotkeyRegistrationState(str, Enum):
    NOT_REQUESTED = "Not requested"
    REQUESTED = "Requested"
    REGISTERED = "Registered"
    REFUSED = "Refused"
    ERROR = "Error"


class GlobalHotkeyTriggerState(str, Enum):
    NOT_REQUESTED = "Not requested"
    WAITING = "Waiting"
    ACCEPTED = "Accepted"
    REFUSED = "Refused"
    CONSUMED = "Consumed"


class GlobalHotkeyReason(str, Enum):
    NOT_REQUESTED = "Explicit global observation hotkeys were not requested"
    REQUESTED = "Global F9, F10, and F7 registration was requested"
    REGISTERED = "Global safety and observation hotkeys are registered"
    UNSUPPORTED = "Global observation hotkeys are unavailable on this platform"
    FILTER_REFUSED = "The native event filter could not be established safely"
    REGISTRATION_REFUSED = "One or more global hotkeys could not be registered"
    REGISTRATION_ERROR = "Global hotkey registration could not complete safely"
    WAITING = "Waiting for one global F7 observation request"
    ACCEPTED = "One global F7 observation request was accepted"
    TRIGGER_REFUSED = "The global F7 observation request was refused"
    CONSUMED = "The one-shot global hotkey invocation was consumed"
    CLEANUP_ERROR = "Global hotkey cleanup could not be confirmed"


class ForegroundGateStatus(str, Enum):
    NOT_CHECKED = "Not checked"
    MATCHED = "Matched"
    PRECHECK_REFUSED = "Pre-check refused"
    POSTCHECK_REFUSED = "Post-check refused"


class ForegroundGateReason(str, Enum):
    NOT_CHECKED = "Not checked"
    MATCHED = "Foreground process matched the validated target"
    NULL_WINDOW = "No foreground window was available"
    ZERO_PROCESS = "The foreground window had no process identity"
    MISMATCH = "The foreground process did not match the validated target"
    API_FAILURE = "The foreground identity API failed"
    UNSUPPORTED_OS = "Foreground identity is unavailable on this operating system"
    UNEXPECTED_FAILURE = "Foreground identity could not be checked safely"


class AudibleCueStatus(str, Enum):
    NOT_EMITTED = "Not emitted"
    EMITTED = "Emitted"
    FAILED = "Failed"


class InactiveComboSignalCandidateReason(str, Enum):
    NOT_REQUESTED = "Explicit inactive-slot candidate observation was not requested"
    MISSING_PREREQUISITE = "Every explicit inactive-slot observation prerequisite is required"
    INVALID_OR_ACTIVE_SLOT = "The selected party slot was invalid or active"
    PROFILE_BUILD_MISMATCH = "A required profile does not match the validated build"
    ACTIVE_PARTY_EVIDENCE_UNAVAILABLE = "Complete active-party evidence was unavailable"
    COMPONENT_PROOF_FAILED = "The selected inactive member component proof failed"
    COMPONENT_PROOF_INCOMPLETE = "A selected-member component-proof read was incomplete"
    SELECTED_EVIDENCE_CHANGED = "Selected member, class, owner, or proof evidence changed"
    CANDIDATES_CHANGED = "One or both inactive-slot candidate values changed"
    CANDIDATE_READ_INCOMPLETE = "The selected adjacent candidate read was incomplete"
    CANDIDATE_READ_REFUSED = "The bounded reader refused the selected candidate read"
    READ_CEILING = "The inactive-slot candidate read ceiling would be exceeded"
    ARITHMETIC_INVALID = "A selected candidate address could not be derived safely"
    BACKEND_FAILURE = "The read-only backend could not complete the inactive-slot transaction"
    UNEXPECTED_FAILURE = "Unexpected inactive-slot candidate observation failure"
    STABLE_UNINTERPRETED_CANDIDATES = "Stable uninterpreted inactive-slot candidates were observed"


class AutomationState(str, Enum):
    UNAVAILABLE = "Unavailable"
    DISABLED = "Disabled"
    ENABLED = "Enabled"


class AutomationRequest(str, Enum):
    NONE = "None"
    TOGGLE = "Toggle"
    EMERGENCY_STOP = "Emergency stop"
    QUIT = "Quit"


class AutomationTransitionReason(str, Enum):
    PRESERVED = "Automation state preserved"
    DEPENDENCIES_UNAVAILABLE = "Automation dependencies unavailable"
    ENABLED = "Synthetic automation generation enabled"
    DISABLED = "Synthetic automation generation disabled"
    EMERGENCY_STOPPED = "Emergency stop invalidated synthetic automation"
    SHUTDOWN = "Shutdown invalidated synthetic automation"
    INVALID_CONTROL = "Invalid automation control refused"


class CombatAction(str, Enum):
    BASIC_ATTACK = "BASIC_ATTACK"


class TargetLockFactState(str, Enum):
    PRESENT = "Present"
    ABSENT = "Absent"
    CHANGED = "Changed"
    UNAVAILABLE = "Unavailable"
    REFUSED = "Refused"
    ERROR = "Error"


class TargetLockMonitorState(str, Enum):
    NOT_REQUESTED = "Not requested"
    VALIDATING = "Validating"
    WAITING = "Waiting"
    READING = "Reading"
    STOPPING = "Stopping"
    STOPPED = "Stopped"


class TargetLockMonitorReason(str, Enum):
    NOT_REQUESTED = "Not requested"
    VALIDATING = "Validating"
    WAITING = "Waiting"
    READING = "Reading"
    TARGET_PRESENT = "Target present"
    TARGET_ABSENT = "Target absent"
    EVIDENCE_CHANGED = "Evidence changed"
    OBSERVATION_UNAVAILABLE = "Observation unavailable"
    FOREGROUND_MISMATCH = "Foreground mismatch"
    FOREGROUND_UNAVAILABLE = "Foreground unavailable"
    TICK_LATE = "Tick late"
    TRANSACTION_EXPIRED = "Transaction expired"
    FACT_EXPIRED = "Fact expired"
    SESSION_LIMIT_REACHED = "Session limit reached"
    VALIDATION_REFUSED = "Validation refused"
    IDENTITY_CHANGED = "Identity changed"
    IDENTITY_REFUSED = "Identity refused"
    READ_PATH_REFUSED = "Read path refused"
    OBSERVATION_REFUSED = "Observation refused"
    UNSUPPORTED_PLATFORM = "Unsupported platform"
    VALIDATION_ERROR = "Validation error"
    IDENTITY_ERROR = "Identity error"
    FOREGROUND_ERROR = "Foreground error"
    READ_PATH_ERROR = "Read path error"
    OBSERVATION_ERROR = "Observation error"
    CLOCK_ERROR = "Clock error"
    SCHEDULER_ERROR = "Scheduler error"
    WORKER_CREATION_FAILED = "Worker creation failed"
    WORKER_ERROR = "Worker error"
    DELIVERY_ERROR = "Delivery error"
    CLEANUP_ERROR = "Cleanup error"
    MALFORMED_DEPENDENCY_RESULT = "Malformed dependency result"
    INVALID_POLICY = "Invalid policy"
    USER_STOP = "User stop"
    EMERGENCY_STOP = "Emergency stop"
    QUIT = "Quit"
    PROCESS_EXIT = "Process exit"
    WINDOW_CLOSE = "Window close"
    SHUTDOWN = "Shutdown"
    GENERATION_REPLACED = "Generation replaced"


class ObservationLeaseState(str, Enum):
    NOT_REQUESTED = "NOT_REQUESTED"
    ACQUIRING = "ACQUIRING"
    ACQUIRED = "ACQUIRED"
    STOPPING = "STOPPING"
    RELEASING = "RELEASING"
    STOPPED = "STOPPED"
    REFUSED = "REFUSED"
    ERROR = "ERROR"


class ObservationLeaseReason(str, Enum):
    NOT_REQUESTED = "NOT_REQUESTED"
    ACQUIRE_REQUESTED = "ACQUIRE_REQUESTED"
    ACQUIRED = "ACQUIRED"
    BUSY = "BUSY"
    ABANDONED = "ABANDONED"
    ACQUIRE_REFUSED = "ACQUIRE_REFUSED"
    ACQUIRE_ERROR = "ACQUIRE_ERROR"
    STOP_REQUESTED = "STOP_REQUESTED"
    ACQUIRE_CANCELLATION_PENDING = "ACQUIRE_CANCELLATION_PENDING"
    OWNER_CLEANUP_PENDING = "OWNER_CLEANUP_PENDING"
    RELEASE_REQUESTED = "RELEASE_REQUESTED"
    RELEASED = "RELEASED"
    OWNER_CLEANUP_ERROR = "OWNER_CLEANUP_ERROR"
    RELEASE_ERROR = "RELEASE_ERROR"
    MALFORMED_BACKEND_RESULT = "MALFORMED_BACKEND_RESULT"
    CONTROL_CONTEXT_ERROR = "CONTROL_CONTEXT_ERROR"
    DELIVERY_ERROR = "DELIVERY_ERROR"


_OBSERVATION_LEASE_STATUS_MATRIX = frozenset(
    {
        (ObservationLeaseState.NOT_REQUESTED, ObservationLeaseReason.NOT_REQUESTED, False),
        (ObservationLeaseState.ACQUIRING, ObservationLeaseReason.ACQUIRE_REQUESTED, False),
        (ObservationLeaseState.ACQUIRED, ObservationLeaseReason.ACQUIRED, False),
        (ObservationLeaseState.STOPPING, ObservationLeaseReason.ACQUIRE_CANCELLATION_PENDING, True),
        (ObservationLeaseState.STOPPING, ObservationLeaseReason.OWNER_CLEANUP_PENDING, True),
        (ObservationLeaseState.STOPPING, ObservationLeaseReason.DELIVERY_ERROR, True),
        (ObservationLeaseState.RELEASING, ObservationLeaseReason.RELEASE_REQUESTED, True),
        (ObservationLeaseState.RELEASING, ObservationLeaseReason.DELIVERY_ERROR, True),
        (ObservationLeaseState.STOPPED, ObservationLeaseReason.STOP_REQUESTED, False),
        (ObservationLeaseState.STOPPED, ObservationLeaseReason.RELEASED, False),
        (ObservationLeaseState.REFUSED, ObservationLeaseReason.BUSY, False),
        (ObservationLeaseState.REFUSED, ObservationLeaseReason.ABANDONED, False),
        (ObservationLeaseState.REFUSED, ObservationLeaseReason.ACQUIRE_REFUSED, False),
        (ObservationLeaseState.ERROR, ObservationLeaseReason.ACQUIRE_ERROR, False),
        (ObservationLeaseState.ERROR, ObservationLeaseReason.ACQUIRE_ERROR, True),
        (ObservationLeaseState.ERROR, ObservationLeaseReason.OWNER_CLEANUP_ERROR, True),
        (ObservationLeaseState.ERROR, ObservationLeaseReason.RELEASE_ERROR, True),
        (ObservationLeaseState.ERROR, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, True),
        (ObservationLeaseState.ERROR, ObservationLeaseReason.CONTROL_CONTEXT_ERROR, False),
        (ObservationLeaseState.ERROR, ObservationLeaseReason.CONTROL_CONTEXT_ERROR, True),
        (ObservationLeaseState.ERROR, ObservationLeaseReason.DELIVERY_ERROR, False),
    }
)


@dataclass(frozen=True)
class ObservationLeaseStatus:
    state: ObservationLeaseState
    reason: ObservationLeaseReason
    cleanup_pending: bool

    def __post_init__(self) -> None:
        if type(self.state) is not ObservationLeaseState:
            raise TypeError("state must be an ObservationLeaseState")
        if type(self.reason) is not ObservationLeaseReason:
            raise TypeError("reason must be an ObservationLeaseReason")
        if type(self.cleanup_pending) is not bool:
            raise TypeError("cleanup_pending must be a bool")
        if (self.state, self.reason, self.cleanup_pending) not in (
            _OBSERVATION_LEASE_STATUS_MATRIX
        ):
            raise ValueError("incoherent observation lease status")


class ForegroundFactState(str, Enum):
    MATCHED = "Matched"
    NOT_FOREGROUND = "Not foreground"
    UNAVAILABLE = "Unavailable"
    ERROR = "Error"


class SafetySessionFactState(str, Enum):
    ACCEPTED = "Accepted"
    CHANGED = "Changed"
    UNAVAILABLE = "Unavailable"
    REFUSED = "Refused"
    ERROR = "Error"


class CadenceFactState(str, Enum):
    DUE = "Due"
    NOT_DUE = "Not due"
    UNAVAILABLE = "Unavailable"


class BasicAttackDecisionStatus(str, Enum):
    PROPOSED = "Proposed"
    NO_PROPOSAL = "No proposal"


class BasicAttackDecisionReason(str, Enum):
    DEPENDENCIES_UNAVAILABLE = "Startup dependencies unavailable"
    AUTOMATION_DISABLED = "Automation disabled"
    EMERGENCY_STOPPED = "Emergency stop active"
    SHUTDOWN = "Shutdown requested"
    POLICY_UNAVAILABLE = "Policy unavailable or unaccepted"
    POLICY_INVALID = "Policy invalid"
    MALFORMED_FACTS = "Facts malformed or conflicting"
    SESSION_CHANGED = "Safety session changed"
    SESSION_UNAVAILABLE = "Safety session unavailable"
    SESSION_REFUSED = "Safety session refused"
    SESSION_ERROR = "Safety session error"
    TARGET_ABSENT = "Target absent"
    TARGET_CHANGED = "Target changed"
    TARGET_UNAVAILABLE = "Target unavailable"
    TARGET_REFUSED = "Target refused"
    TARGET_ERROR = "Target error"
    TARGET_STALE = "Target stale"
    FOREGROUND_MISMATCH = "Foreground mismatch"
    FOREGROUND_UNAVAILABLE = "Foreground unavailable"
    FOREGROUND_ERROR = "Foreground error"
    FOREGROUND_STALE = "Foreground stale"
    CADENCE_UNAVAILABLE = "Cadence unavailable"
    CADENCE_NOT_DUE = "Cadence not due"
    BASIC_ATTACK_PROPOSED = "Would perform BASIC_ATTACK"
    PROPOSAL_LIMIT_REACHED = "Dry-run proposal limit reached"
    BASIC_ATTACK_DELIVERED = "One BASIC_ATTACK action delivered"
    INPUT_REFUSED = "Controlled input refused"
    INPUT_DELIVERY_FAILED = "Controlled input delivery failed"
    ACTION_LIMIT_REACHED = "One-action input limit reached"
    ACTION_CEILING_REACHED = "Accepted-action ceiling reached"
    ENABLED_DURATION_REACHED = "Enabled-duration ceiling reached"
    ACTION_EXECUTING = "BASIC_ATTACK action executing"


@dataclass(frozen=True)
class AutomationControlFact:
    automation_state: AutomationState
    request: AutomationRequest
    automation_generation: int
    emergency_generation: int
    shutdown_requested: bool


@dataclass(frozen=True)
class AutomationTransition:
    automation_state: AutomationState
    reason: AutomationTransitionReason
    automation_generation: int
    emergency_generation: int
    shutdown_requested: bool


@dataclass(frozen=True)
class BasicAttackPolicy:
    accepted: bool
    policy_generation: int
    target_maximum_age_ns: int
    foreground_maximum_age_ns: int
    proposal_maximum_age_ns: int


@dataclass(frozen=True)
class BasicAttackDryRunPolicy:
    """Accepted, bounded production policy for proposal-only dry-run use."""

    decision_policy: BasicAttackPolicy
    decision_interval_ns: int
    maximum_proposal_count: int


BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS = 250
BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS = 1_000
BASIC_ATTACK_ASSIST_DEFAULT_INTERVAL_MS = 500
BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING = 240


@dataclass(frozen=True)
class BasicAttackAssistPolicy:
    """Accepted bounded policy for recurring foreground BASIC_ATTACK actions."""

    decision_policy: BasicAttackPolicy
    action_interval_ns: int
    maximum_action_count: int
    maximum_enabled_duration_ns: int

    def __post_init__(self) -> None:
        if type(self.decision_policy) is not BasicAttackPolicy:
            raise TypeError("decision_policy must be a BasicAttackPolicy")
        if (
            type(self.action_interval_ns) is not int
            or self.action_interval_ns % 1_000_000 != 0
            or not BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS * 1_000_000
            <= self.action_interval_ns
            <= BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS * 1_000_000
        ):
            raise ValueError(
                "action_interval_ns must be a whole-millisecond integer from "
                f"{BASIC_ATTACK_ASSIST_MINIMUM_INTERVAL_MS} through "
                f"{BASIC_ATTACK_ASSIST_MAXIMUM_INTERVAL_MS} milliseconds"
            )
        if (
            type(self.maximum_action_count) is not int
            or self.maximum_action_count < 1
            or self.maximum_action_count
            > BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING
        ):
            raise ValueError(
                "maximum_action_count must be an integer from 1 through "
                f"{BASIC_ATTACK_ASSIST_PRODUCTION_ACTION_CEILING}"
            )
        if (
            type(self.maximum_enabled_duration_ns) is not int
            or self.maximum_enabled_duration_ns <= 0
        ):
            raise ValueError(
                "maximum_enabled_duration_ns must be a positive integer"
            )


@dataclass(frozen=True)
class TargetLockFact:
    state: TargetLockFactState
    observed_at_ns: int
    session_generation: int
    monitor_generation: int
    transaction_generation: int
    # A successful P4 fact is published only after the final foreground check.
    # The transaction start is retained as a conservative lower-bound timestamp
    # for that check without adding another native call or clock dependency.
    foreground_checked_not_before_ns: int | None = field(
        default=None,
        compare=False,
        repr=False,
    )


@dataclass(frozen=True)
class TargetLockMonitorStatus:
    state: TargetLockMonitorState
    reason: TargetLockMonitorReason
    fact_state: TargetLockFactState | None
    cleanup_pending: bool

    def __post_init__(self) -> None:
        if type(self.state) is not TargetLockMonitorState:
            raise TypeError("state must be a TargetLockMonitorState")
        if type(self.reason) is not TargetLockMonitorReason:
            raise TypeError("reason must be a TargetLockMonitorReason")
        if self.fact_state is not None and type(self.fact_state) is not TargetLockFactState:
            raise TypeError("fact_state must be a TargetLockFactState or None")
        if type(self.cleanup_pending) is not bool:
            raise TypeError("cleanup_pending must be a bool")
        if self.cleanup_pending and self.state is not TargetLockMonitorState.STOPPING:
            raise ValueError("cleanup_pending is valid only while stopping")
        fact_reason = {
            TargetLockMonitorReason.TARGET_PRESENT: TargetLockFactState.PRESENT,
            TargetLockMonitorReason.TARGET_ABSENT: TargetLockFactState.ABSENT,
        }.get(self.reason)
        if self.fact_state is not None and (
            self.state is not TargetLockMonitorState.WAITING
            or self.fact_state is not fact_reason
        ):
            raise ValueError("fact_state must match a waiting target fact reason")
        if fact_reason is not None and self.fact_state is not fact_reason:
            raise ValueError("target fact reasons require their matching fact_state")


@dataclass(frozen=True)
class ForegroundFact:
    state: ForegroundFactState
    checked_at_ns: int
    session_generation: int
    monitor_generation: int


@dataclass(frozen=True)
class SafetySessionFact:
    state: SafetySessionFactState
    automation_generation: int
    session_generation: int
    monitor_generation: int
    hotkey_generation: int
    emergency_generation: int
    input_generation: int


@dataclass(frozen=True)
class CadenceState:
    state: CadenceFactState
    current_time_ns: int
    next_due_at_ns: int
    policy_generation: int
    attempt_generation: int


@dataclass(frozen=True)
class BasicAttackDecisionContext:
    now_ns: int
    control: AutomationControlFact
    policy: BasicAttackPolicy | None
    safety_session: SafetySessionFact
    target_lock: TargetLockFact
    foreground: ForegroundFact
    cadence: CadenceState


@dataclass(frozen=True)
class BasicAttackProposal:
    action: CombatAction
    created_at_ns: int
    expires_at_ns: int
    policy_generation: int
    automation_generation: int
    emergency_generation: int
    session_generation: int
    monitor_generation: int
    transaction_generation: int
    hotkey_generation: int
    input_generation: int
    attempt_generation: int


@dataclass(frozen=True)
class BasicAttackDecision:
    status: BasicAttackDecisionStatus
    reason: BasicAttackDecisionReason
    proposal: BasicAttackProposal | None


@dataclass(frozen=True)
class BasicAttackDryRunStatus:
    """Current-only sanitized production dry-run presentation contract."""

    requested: bool
    prerequisites_accepted: bool
    automation: AutomationState
    decision_reason: BasicAttackDecisionReason
    proposal_count: int
    proposal_limit: int
    proposal_available: bool

    def __post_init__(self) -> None:
        if type(self.requested) is not bool:
            raise TypeError("requested must be a bool")
        if type(self.prerequisites_accepted) is not bool:
            raise TypeError("prerequisites_accepted must be a bool")
        if type(self.automation) is not AutomationState:
            raise TypeError("automation must be an AutomationState")
        if type(self.decision_reason) is not BasicAttackDecisionReason:
            raise TypeError("decision_reason must be a BasicAttackDecisionReason")
        if type(self.proposal_count) is not int or self.proposal_count < 0:
            raise ValueError("proposal_count must be a non-negative integer")
        if type(self.proposal_limit) is not int or self.proposal_limit < 0:
            raise ValueError("proposal_limit must be a non-negative integer")
        if self.proposal_count > self.proposal_limit:
            raise ValueError("proposal_count cannot exceed proposal_limit")
        if type(self.proposal_available) is not bool:
            raise TypeError("proposal_available must be a bool")


@dataclass(frozen=True)
class ControlledBasicAttackStatus:
    """Current-only presentation for the one-action controlled-input mode."""

    requested: bool
    prerequisites_accepted: bool
    automation: AutomationState
    decision_reason: BasicAttackDecisionReason
    action_count: int
    action_limit: int
    current_action_available: bool

    def __post_init__(self) -> None:
        if type(self.requested) is not bool:
            raise TypeError("requested must be a bool")
        if type(self.prerequisites_accepted) is not bool:
            raise TypeError("prerequisites_accepted must be a bool")
        if type(self.automation) is not AutomationState:
            raise TypeError("automation must be an AutomationState")
        if type(self.decision_reason) is not BasicAttackDecisionReason:
            raise TypeError("decision_reason must be a BasicAttackDecisionReason")
        if type(self.action_count) is not int or self.action_count not in {0, 1}:
            raise ValueError("action_count must be zero or one")
        if type(self.action_limit) is not int or self.action_limit != 1:
            raise ValueError("action_limit must be exactly one")
        if type(self.current_action_available) is not bool:
            raise TypeError("current_action_available must be a bool")


@dataclass(frozen=True)
class BasicAttackAssistStatus:
    """Current-only presentation for recurring foreground BASIC_ATTACK assist."""

    requested: bool
    prerequisites_accepted: bool
    automation: AutomationState
    decision_reason: BasicAttackDecisionReason
    action_count: int
    action_limit: int
    action_interval_ms: int
    enabled_duration_ceiling_seconds: int
    current_action_available: bool
    action_executing: bool
    session_bound_active: bool
    session_bound_reached: bool

    def __post_init__(self) -> None:
        if type(self.requested) is not bool:
            raise TypeError("requested must be a bool")
        if type(self.prerequisites_accepted) is not bool:
            raise TypeError("prerequisites_accepted must be a bool")
        if type(self.automation) is not AutomationState:
            raise TypeError("automation must be an AutomationState")
        if type(self.decision_reason) is not BasicAttackDecisionReason:
            raise TypeError("decision_reason must be a BasicAttackDecisionReason")
        if type(self.action_count) is not int or self.action_count < 0:
            raise ValueError("action_count must be a non-negative integer")
        if type(self.action_limit) is not int or self.action_limit <= 0:
            raise ValueError("action_limit must be a positive integer")
        if self.action_count > self.action_limit:
            raise ValueError("action_count cannot exceed action_limit")
        if (
            type(self.action_interval_ms) is not int
            or self.action_interval_ms < 0
        ):
            raise ValueError("action_interval_ms must be a non-negative integer")
        if (
            type(self.enabled_duration_ceiling_seconds) is not int
            or self.enabled_duration_ceiling_seconds < 0
        ):
            raise ValueError(
                "enabled_duration_ceiling_seconds must be a non-negative integer"
            )
        for name in (
            "current_action_available",
            "action_executing",
            "session_bound_active",
            "session_bound_reached",
        ):
            if type(getattr(self, name)) is not bool:
                raise TypeError(f"{name} must be a bool")
        if self.action_executing and self.current_action_available:
            raise ValueError("an executing action cannot also be available")
        if self.session_bound_active and self.session_bound_reached:
            raise ValueError("a reached session bound cannot remain active")


@dataclass(frozen=True)
class ActiveSlotObservationResult:
    """Sanitized result of one diagnostic active-party-slot transaction."""

    status: ActiveSlotObservationState
    active_slot: int | None
    evidence: str
    reason: str

    @classmethod
    def not_requested(cls) -> "ActiveSlotObservationResult":
        return cls(
            status=ActiveSlotObservationState.NOT_REQUESTED,
            active_slot=None,
            evidence="No active-party evidence was read.",
            reason="Observation requires the explicit --observe-active-slot opt-in.",
        )

    @classmethod
    def refused(cls, reason: str) -> "ActiveSlotObservationResult":
        return cls(
            status=ActiveSlotObservationState.REFUSED,
            active_slot=None,
            evidence="No active party slot was accepted.",
            reason=reason,
        )


@dataclass(frozen=True, init=False)
class TargetLockObservationResult:
    """Sanitized result of one diagnostic target-lock transaction."""

    status: TargetLockObservationState
    target_present: bool | None
    evidence: str
    reason: str
    reason_code: TargetLockObservationReason

    def __init__(
        self,
        status: TargetLockObservationState,
        target_present: bool | None,
        evidence: str,
        reason: str,
        reason_code: TargetLockObservationReason | object = _TARGET_LOCK_REASON_UNSET,
    ) -> None:
        resolved_reason = (
            _derive_target_lock_observation_reason(status, target_present)
            if reason_code is _TARGET_LOCK_REASON_UNSET
            else reason_code
        )
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "target_present", target_present)
        object.__setattr__(self, "evidence", evidence)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "reason_code", resolved_reason)
        self.__post_init__()

    def __post_init__(self) -> None:
        if not isinstance(self.status, TargetLockObservationState):
            raise TypeError("status must be a TargetLockObservationState")
        if self.target_present is not None and not isinstance(
            self.target_present, bool
        ):
            raise TypeError("target_present must be a bool or None")
        if not isinstance(self.evidence, str) or not self.evidence.strip():
            raise TypeError("evidence must be non-empty text")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise TypeError("reason must be non-empty text")
        if not isinstance(self.reason_code, TargetLockObservationReason):
            raise TypeError("reason_code must be a TargetLockObservationReason")

        allowed_reasons = {
            TargetLockObservationState.NOT_REQUESTED: {
                TargetLockObservationReason.NOT_REQUESTED,
            },
            TargetLockObservationState.OBSERVED: {
                TargetLockObservationReason.TARGET_PRESENT,
                TargetLockObservationReason.TARGET_ABSENT,
            },
            TargetLockObservationState.UNAVAILABLE: {
                TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED,
                TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
                TargetLockObservationReason.OBSERVATION_UNAVAILABLE,
                TargetLockObservationReason.PARTIAL_READ,
                TargetLockObservationReason.POINTER_OR_COMPONENT_UNAVAILABLE,
            },
            TargetLockObservationState.REFUSED: {
                TargetLockObservationReason.PREREQUISITE_REFUSED,
                TargetLockObservationReason.READER_REFUSED,
                TargetLockObservationReason.BUILD_OR_PROFILE_REFUSED,
            },
            TargetLockObservationState.ERROR: {
                TargetLockObservationReason.BACKEND_ERROR,
                TargetLockObservationReason.UNEXPECTED_ERROR,
            },
        }
        if self.reason_code not in allowed_reasons[self.status]:
            raise ValueError("reason_code is not coherent with status")
        if self.status is TargetLockObservationState.OBSERVED:
            if self.target_present is None:
                raise ValueError("observed target-lock results require a Boolean value")
            expected_reason = (
                TargetLockObservationReason.TARGET_PRESENT
                if self.target_present
                else TargetLockObservationReason.TARGET_ABSENT
            )
            if self.reason_code is not expected_reason:
                raise ValueError(
                    "reason_code is not coherent with target_present"
                )
        elif self.target_present is not None:
            raise ValueError(
                "non-observed target-lock results cannot contain target evidence"
            )

    @classmethod
    def not_requested(cls) -> "TargetLockObservationResult":
        return cls(
            status=TargetLockObservationState.NOT_REQUESTED,
            target_present=None,
            evidence="No target-lock evidence was read.",
            reason="Observation requires the explicit --observe-target-lock opt-in.",
            reason_code=TargetLockObservationReason.NOT_REQUESTED,
        )

    @classmethod
    def refused(cls, reason: str) -> "TargetLockObservationResult":
        return cls(
            status=TargetLockObservationState.REFUSED,
            target_present=None,
            evidence="No target-lock state was accepted.",
            reason=reason,
            reason_code=TargetLockObservationReason.PREREQUISITE_REFUSED,
        )


def _derive_target_lock_observation_reason(
    status: TargetLockObservationState,
    target_present: bool | None,
) -> TargetLockObservationReason:
    """Derive only the broadest safe code for legacy four-argument callers."""

    if status is TargetLockObservationState.NOT_REQUESTED:
        return TargetLockObservationReason.NOT_REQUESTED
    if status is TargetLockObservationState.OBSERVED:
        if target_present is True:
            return TargetLockObservationReason.TARGET_PRESENT
        if target_present is False:
            return TargetLockObservationReason.TARGET_ABSENT
        return TargetLockObservationReason.OBSERVATION_UNAVAILABLE
    if status is TargetLockObservationState.UNAVAILABLE:
        return TargetLockObservationReason.OBSERVATION_UNAVAILABLE
    if status is TargetLockObservationState.REFUSED:
        return TargetLockObservationReason.PREREQUISITE_REFUSED
    if status is TargetLockObservationState.ERROR:
        return TargetLockObservationReason.UNEXPECTED_ERROR
    raise TypeError("status must be a TargetLockObservationState")


@dataclass(frozen=True)
class ComboVerifierResult:
    """Categorical result with all private verifier evidence discarded."""

    status: ComboVerifierStatus
    class_relation: ComboClassRelation
    ownership_relation: ComboOwnershipRelation
    geometry_state: ComboGeometryState
    sample_stability: ComboSampleStability
    sample_change: ComboSampleChange | None
    reason: ComboVerifierReason

    @classmethod
    def not_requested(cls) -> "ComboVerifierResult":
        return cls(
            ComboVerifierStatus.NOT_REQUESTED,
            ComboClassRelation.UNAVAILABLE,
            ComboOwnershipRelation.UNAVAILABLE,
            ComboGeometryState.UNAVAILABLE,
            ComboSampleStability.NOT_OBSERVED,
            None,
            ComboVerifierReason.NOT_REQUESTED,
        )

    @classmethod
    def refused_prerequisite(cls) -> "ComboVerifierResult":
        return cls(
            ComboVerifierStatus.REFUSED,
            ComboClassRelation.UNAVAILABLE,
            ComboOwnershipRelation.UNAVAILABLE,
            ComboGeometryState.UNAVAILABLE,
            ComboSampleStability.NOT_OBSERVED,
            None,
            ComboVerifierReason.PREREQUISITE_REQUIRED,
        )


@dataclass(frozen=True)
class ComboSignalCandidateResult:
    """Sanitized result containing only stable signed candidate values."""

    status: ComboSignalCandidateStatus
    reason: ComboSignalCandidateReason
    sample_stability: ComboSampleStability
    candidate_a: int | None
    candidate_b: int | None

    @classmethod
    def not_requested(cls) -> "ComboSignalCandidateResult":
        return cls(
            ComboSignalCandidateStatus.NOT_REQUESTED,
            ComboSignalCandidateReason.NOT_REQUESTED,
            ComboSampleStability.NOT_OBSERVED,
            None,
            None,
        )

    @classmethod
    def refused_prerequisite(cls) -> "ComboSignalCandidateResult":
        return cls(
            ComboSignalCandidateStatus.REFUSED,
            ComboSignalCandidateReason.PREREQUISITE_REQUIRED,
            ComboSampleStability.NOT_OBSERVED,
            None,
            None,
        )


@dataclass(frozen=True)
class InactiveComboSignalCandidateResult:
    """Sanitized result for exactly one selected inactive party slot."""

    status: InactiveComboSignalCandidateStatus
    reason: InactiveComboSignalCandidateReason
    selected_party_slot: int | None
    proof_stability: ComboSampleStability
    candidate_a: int | None
    candidate_b: int | None

    @classmethod
    def not_requested(cls) -> "InactiveComboSignalCandidateResult":
        return cls(
            InactiveComboSignalCandidateStatus.NOT_REQUESTED,
            InactiveComboSignalCandidateReason.NOT_REQUESTED,
            None,
            ComboSampleStability.NOT_OBSERVED,
            None,
            None,
        )

    @classmethod
    def refused_prerequisite(cls) -> "InactiveComboSignalCandidateResult":
        return cls(
            InactiveComboSignalCandidateStatus.REFUSED,
            InactiveComboSignalCandidateReason.MISSING_PREREQUISITE,
            None,
            ComboSampleStability.NOT_OBSERVED,
            None,
            None,
        )


@dataclass(frozen=True)
class ComboCorrelationResult:
    """Categorical catalog membership with the candidate pair discarded."""

    status: ComboCorrelationStatus
    reason: ComboCorrelationReason
    scope: ComboCorrelationScope

    @classmethod
    def not_requested(cls) -> "ComboCorrelationResult":
        return cls(
            ComboCorrelationStatus.NOT_REQUESTED,
            ComboCorrelationReason.NOT_REQUESTED,
            ComboCorrelationScope.NOT_OBSERVED,
        )

    @classmethod
    def refused(
        cls,
        reason: ComboCorrelationReason = ComboCorrelationReason.PREREQUISITE_REQUIRED,
    ) -> "ComboCorrelationResult":
        return cls(
            ComboCorrelationStatus.REFUSED,
            reason,
            ComboCorrelationScope.NOT_OBSERVED,
        )

    @classmethod
    def unavailable(
        cls, scope: ComboCorrelationScope
    ) -> "ComboCorrelationResult":
        return cls(
            ComboCorrelationStatus.UNAVAILABLE,
            ComboCorrelationReason.STABLE_PAIR_UNAVAILABLE,
            scope,
        )

    @classmethod
    def changed(cls, scope: ComboCorrelationScope) -> "ComboCorrelationResult":
        return cls(
            ComboCorrelationStatus.CHANGED,
            ComboCorrelationReason.OBSERVATION_CHANGED,
            scope,
        )

    @classmethod
    def error(cls) -> "ComboCorrelationResult":
        return cls(
            ComboCorrelationStatus.ERROR,
            ComboCorrelationReason.OBSERVATION_ERROR,
            ComboCorrelationScope.NOT_OBSERVED,
        )


@dataclass(frozen=True)
class ArmedInactiveComboResult:
    """Sanitized state for one prevalidated armed 3E-C invocation."""

    state: ArmedInactiveComboState
    reason: ArmedInactiveComboReason
    selected_party_slot: int | None
    proof_stability: ComboSampleStability
    candidate_a: int | None
    candidate_b: int | None
    transaction_ms: int | None
    foreground_status: ForegroundGateStatus
    foreground_reason: ForegroundGateReason
    cue_status: AudibleCueStatus

    @classmethod
    def not_requested(cls) -> "ArmedInactiveComboResult":
        return cls(
            ArmedInactiveComboState.NOT_REQUESTED,
            ArmedInactiveComboReason.NOT_REQUESTED,
            None,
            ComboSampleStability.NOT_OBSERVED,
            None,
            None,
            None,
            ForegroundGateStatus.NOT_CHECKED,
            ForegroundGateReason.NOT_CHECKED,
            AudibleCueStatus.NOT_EMITTED,
        )


@dataclass(frozen=True)
class GlobalHotkeyResult:
    """Categorical global-hotkey state with all native details discarded."""

    registration: GlobalHotkeyRegistrationState
    registration_reason: GlobalHotkeyReason
    trigger: GlobalHotkeyTriggerState
    trigger_reason: GlobalHotkeyReason

    @classmethod
    def not_requested(cls) -> "GlobalHotkeyResult":
        return cls(
            GlobalHotkeyRegistrationState.NOT_REQUESTED,
            GlobalHotkeyReason.NOT_REQUESTED,
            GlobalHotkeyTriggerState.NOT_REQUESTED,
            GlobalHotkeyReason.NOT_REQUESTED,
        )


@dataclass(frozen=True)
class MemoryStatus:
    connected: bool
    build_validation: BuildValidationState
    build_label: str
    read_path_verification: ReadPathVerificationState
    read_path_detail: str
    active_slot_observation: ActiveSlotObservationResult
    target_lock_observation: TargetLockObservationResult
    combo_verification: ComboVerifierResult
    combo_signal_candidates: ComboSignalCandidateResult
    inactive_combo_signal_candidates: InactiveComboSignalCandidateResult
    combo_correlation: ComboCorrelationResult
    armed_inactive_combo: ArmedInactiveComboResult
    state_available: bool
    detail: str


@dataclass(frozen=True)
class EngineSnapshot:
    mode: str
    automation: AutomationState
    memory: MemoryStatus
    input_available: bool
    allowed_inputs: tuple[str, ...]
    hotkey_scope: str
    global_hotkeys: GlobalHotkeyResult
    last_event: str
