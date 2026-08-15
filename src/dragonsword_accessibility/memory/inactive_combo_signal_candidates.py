"""One-shot observation of candidates on one explicitly selected inactive slot.

Each sample independently repeats the complete active-party resolver, selects
the same requested inactive member from that fresh tuple, proves only that
member's ComboComponent class and immediate owner, and performs one adjacent
two-byte read. All pointer-bearing evidence remains private.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from dragonsword_accessibility.memory.active_slot import (
    ActiveSlotObservationProfile,
    _ObservationStopped,
    _read_resolved_active_party_sample,
)
from dragonsword_accessibility.memory.build_validation import BuildValidationSession
from dragonsword_accessibility.memory.combo_component import (
    ComboVerifierProfile,
    _BudgetedReader,
    _MemberComboProof,
    _VerifierStopped,
    _checked_add,
    _prerequisite_failure,
    _read_member_combo_component_proof,
)
from dragonsword_accessibility.memory.combo_signal_candidates import (
    ComboSignalCandidateProfile,
)
from dragonsword_accessibility.memory.read_path import ReadPathVerificationResult
from dragonsword_accessibility.memory.reader import (
    MemoryReader,
    MemoryReadReason,
    MemoryReadState,
    ValidatedProcessMemoryReader,
)
from dragonsword_accessibility.models import (
    ActiveSlotObservationState,
    ComboClassRelation,
    ComboOwnershipRelation,
    ComboSampleStability,
    ComboVerifierReason,
    ComboVerifierStatus,
    InactiveComboSignalCandidateReason,
    InactiveComboSignalCandidateResult,
    InactiveComboSignalCandidateStatus,
)


_MAX_SAMPLE_READS = 20
_MAX_TRANSACTION_READS = 40


@dataclass(frozen=True)
class _InactiveCandidateSample:
    active_evidence: object
    active_slot: int
    active_member: int
    selected_slot: int
    selected_member: int
    proof: _MemberComboProof
    candidate_a: int
    candidate_b: int


class _InactiveCandidateStopped(RuntimeError):
    def __init__(self, result: InactiveComboSignalCandidateResult) -> None:
        super().__init__(result.reason.value)
        self.result = result


ReaderFactory = Callable[[BuildValidationSession], MemoryReader]


def observe_inactive_combo_signal_candidates(
    session: BuildValidationSession,
    read_path_verification: ReadPathVerificationResult,
    active_profile: ActiveSlotObservationProfile,
    combo_profile: ComboVerifierProfile,
    signal_profile: ComboSignalCandidateProfile,
    inactive_party_slot: object,
    reader_factory: ReaderFactory = ValidatedProcessMemoryReader,
) -> InactiveComboSignalCandidateResult:
    """Observe one selected inactive slot twice, with at most 40 reads total."""

    if not _valid_party_slot(inactive_party_slot):
        return _failure(
            InactiveComboSignalCandidateStatus.REFUSED,
            InactiveComboSignalCandidateReason.INVALID_OR_ACTIVE_SLOT,
        )
    assert isinstance(inactive_party_slot, int)
    combo_failure = _prerequisite_failure(
        session, read_path_verification, active_profile, combo_profile
    )
    if combo_failure is not None:
        return _from_verifier_failure(combo_failure.status, combo_failure.reason)
    if session.result.executable_sha256 != signal_profile.build_executable_sha256:
        return _failure(
            InactiveComboSignalCandidateStatus.REFUSED,
            InactiveComboSignalCandidateReason.PROFILE_BUILD_MISMATCH,
        )
    identity = session.result.identity
    assert identity is not None and identity.module_base is not None

    try:
        reader = _BudgetedReader(
            reader_factory(session),
            max_sample_reads=_MAX_SAMPLE_READS,
            max_transaction_reads=_MAX_TRANSACTION_READS,
        )
        reader.begin_sample()
        first = _read_inactive_candidate_sample(
            reader,
            identity.module_base,
            active_profile,
            combo_profile,
            signal_profile,
            inactive_party_slot,
        )
        reader.begin_sample()
        second = _read_inactive_candidate_sample(
            reader,
            identity.module_base,
            active_profile,
            combo_profile,
            signal_profile,
            inactive_party_slot,
        )
    except _ObservationStopped as stopped:
        if stopped.result.status is ActiveSlotObservationState.ERROR:
            return _failure(
                InactiveComboSignalCandidateStatus.ERROR,
                InactiveComboSignalCandidateReason.BACKEND_FAILURE,
            )
        return _failure(
            InactiveComboSignalCandidateStatus.UNAVAILABLE,
            InactiveComboSignalCandidateReason.ACTIVE_PARTY_EVIDENCE_UNAVAILABLE,
        )
    except _InactiveCandidateStopped as stopped:
        return stopped.result
    except _VerifierStopped as stopped:
        return _from_verifier_failure(stopped.result.status, stopped.result.reason)
    except Exception:
        return _failure(
            InactiveComboSignalCandidateStatus.ERROR,
            InactiveComboSignalCandidateReason.UNEXPECTED_FAILURE,
        )

    if _selected_evidence_changed(first, second):
        return _failure(
            InactiveComboSignalCandidateStatus.UNAVAILABLE,
            InactiveComboSignalCandidateReason.SELECTED_EVIDENCE_CHANGED,
            ComboSampleStability.CHANGED,
        )
    if (
        first.candidate_a != second.candidate_a
        or first.candidate_b != second.candidate_b
    ):
        return _failure(
            InactiveComboSignalCandidateStatus.UNAVAILABLE,
            InactiveComboSignalCandidateReason.CANDIDATES_CHANGED,
            ComboSampleStability.CHANGED,
        )
    return InactiveComboSignalCandidateResult(
        InactiveComboSignalCandidateStatus.OBSERVED,
        InactiveComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
        inactive_party_slot,
        ComboSampleStability.STABLE,
        first.candidate_a,
        first.candidate_b,
    )


def _read_inactive_candidate_sample(
    reader: _BudgetedReader,
    module_base: int,
    active_profile: ActiveSlotObservationProfile,
    combo_profile: ComboVerifierProfile,
    signal_profile: ComboSignalCandidateProfile,
    selected_slot: int,
) -> _InactiveCandidateSample:
    active = _read_resolved_active_party_sample(reader, module_base, active_profile)
    if selected_slot == active.active_slot:
        raise _InactiveCandidateStopped(_failure(
            InactiveComboSignalCandidateStatus.REFUSED,
            InactiveComboSignalCandidateReason.INVALID_OR_ACTIVE_SLOT,
        ))
    selected_member = active.raw.party[selected_slot - 1]
    proof = _read_member_combo_component_proof(
        reader,
        module_base,
        selected_member,
        combo_profile,
    )
    if (
        proof.component in active.raw.party
        or proof.class_pointer in active.raw.party
        or proof.component == proof.class_pointer
        or proof.immediate_outer not in active.raw.party
        or proof.class_relation is not ComboClassRelation.EXPECTED
        or proof.ownership_relation is not ComboOwnershipRelation.ACTIVE_MEMBER
        or proof.immediate_outer != selected_member
    ):
        raise _InactiveCandidateStopped(_failure(
            InactiveComboSignalCandidateStatus.REFUSED,
            InactiveComboSignalCandidateReason.COMPONENT_PROOF_FAILED,
        ))
    candidate_address = _checked_add(
        proof.component, signal_profile.candidate_a_offset
    )
    result = reader.read(candidate_address, 2)
    if result.state is MemoryReadState.SUCCESS and len(result.data) == 2:
        return _InactiveCandidateSample(
            active.raw,
            active.active_slot,
            active.active_party_member,
            selected_slot,
            selected_member,
            proof,
            int.from_bytes(result.data[:1], "little", signed=True),
            int.from_bytes(result.data[1:], "little", signed=True),
        )
    if result.reason is MemoryReadReason.PARTIAL_READ or (
        result.state is MemoryReadState.SUCCESS and len(result.data) != 2
    ):
        raise _InactiveCandidateStopped(_failure(
            InactiveComboSignalCandidateStatus.UNAVAILABLE,
            InactiveComboSignalCandidateReason.CANDIDATE_READ_INCOMPLETE,
        ))
    if result.state is MemoryReadState.REFUSED:
        raise _InactiveCandidateStopped(_failure(
            InactiveComboSignalCandidateStatus.REFUSED,
            InactiveComboSignalCandidateReason.CANDIDATE_READ_REFUSED,
        ))
    raise _InactiveCandidateStopped(_failure(
        InactiveComboSignalCandidateStatus.ERROR,
        InactiveComboSignalCandidateReason.BACKEND_FAILURE,
    ))


def _selected_evidence_changed(
    first: _InactiveCandidateSample,
    second: _InactiveCandidateSample,
) -> bool:
    """Accept only independently valid pool-position movement."""

    if (
        first.active_evidence != second.active_evidence
        or first.active_slot != second.active_slot
        or first.active_member != second.active_member
        or first.selected_slot != second.selected_slot
        or first.selected_member != second.selected_member
    ):
        return True
    first_proof = first.proof
    second_proof = second.proof
    stable_fields = (
        "component",
        "component_fname",
        "class_pointer",
        "immediate_outer",
        "comparison_index",
        "number",
        "name_block_pointer",
        "entry_header",
        "class_name",
        "class_relation",
        "ownership_relation",
    )
    return any(
        getattr(first_proof, field) != getattr(second_proof, field)
        for field in stable_fields
    )


def _from_verifier_failure(
    status: ComboVerifierStatus,
    reason: ComboVerifierReason,
) -> InactiveComboSignalCandidateResult:
    if reason is ComboVerifierReason.READ_CEILING:
        inactive_reason = InactiveComboSignalCandidateReason.READ_CEILING
    elif reason is ComboVerifierReason.ARITHMETIC_INVALID:
        inactive_reason = InactiveComboSignalCandidateReason.ARITHMETIC_INVALID
    elif reason is ComboVerifierReason.READ_INCOMPLETE:
        inactive_reason = InactiveComboSignalCandidateReason.COMPONENT_PROOF_INCOMPLETE
    elif reason in (
        ComboVerifierReason.BACKEND_FAILURE,
        ComboVerifierReason.UNEXPECTED_FAILURE,
    ):
        inactive_reason = InactiveComboSignalCandidateReason.BACKEND_FAILURE
    elif reason in (
        ComboVerifierReason.BUILD_NOT_VALIDATED,
        ComboVerifierReason.ACTIVE_PROFILE_MISMATCH,
        ComboVerifierReason.COMBO_PROFILE_MISMATCH,
    ):
        inactive_reason = InactiveComboSignalCandidateReason.PROFILE_BUILD_MISMATCH
    elif reason in (
        ComboVerifierReason.READ_PATH_NOT_VERIFIED,
        ComboVerifierReason.HANDLE_UNAVAILABLE,
        ComboVerifierReason.MODULE_BASE_UNAVAILABLE,
    ):
        inactive_reason = InactiveComboSignalCandidateReason.MISSING_PREREQUISITE
    elif reason is ComboVerifierReason.ACTIVE_EVIDENCE_UNAVAILABLE:
        inactive_reason = (
            InactiveComboSignalCandidateReason.ACTIVE_PARTY_EVIDENCE_UNAVAILABLE
        )
    else:
        inactive_reason = InactiveComboSignalCandidateReason.COMPONENT_PROOF_FAILED
    inactive_status = {
        ComboVerifierStatus.ERROR: InactiveComboSignalCandidateStatus.ERROR,
        ComboVerifierStatus.UNAVAILABLE: InactiveComboSignalCandidateStatus.UNAVAILABLE,
    }.get(status, InactiveComboSignalCandidateStatus.REFUSED)
    return _failure(inactive_status, inactive_reason)


def _valid_party_slot(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 3


def _failure(
    status: InactiveComboSignalCandidateStatus,
    reason: InactiveComboSignalCandidateReason,
    proof_stability: ComboSampleStability = ComboSampleStability.NOT_OBSERVED,
) -> InactiveComboSignalCandidateResult:
    return InactiveComboSignalCandidateResult(
        status,
        reason,
        None,
        proof_stability,
        None,
        None,
    )
