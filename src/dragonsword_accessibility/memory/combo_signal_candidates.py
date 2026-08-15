"""One-shot observation of two uninterpreted active combo-signal candidates.

Each sample independently completes the Milestone 3E-A active component proof
before one adjacent two-byte read. Private component/FName evidence never
crosses this module's public result boundary.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
import re

from dragonsword_accessibility.memory.active_slot import (
    ActiveSlotObservationProfile,
    _ObservationStopped,
)
from dragonsword_accessibility.memory.build_validation import BuildValidationSession
from dragonsword_accessibility.memory.combo_component import (
    ComboVerifierProfile,
    _BudgetedReader,
    _VerifierStopped,
    _categorize_sample_change,
    _checked_add,
    _prerequisite_failure,
    _read_sample,
)
from dragonsword_accessibility.memory.read_path import ReadPathVerificationResult
from dragonsword_accessibility.memory.reader import (
    MemoryReader,
    MemoryReadReason,
    MemoryReadState,
    ValidatedProcessMemoryReader,
)
from dragonsword_accessibility.models import (
    ComboClassRelation,
    ComboOwnershipRelation,
    ComboSampleChange,
    ComboSampleStability,
    ComboSignalCandidateReason,
    ComboSignalCandidateResult,
    ComboSignalCandidateStatus,
    ComboVerifierReason,
    ComboVerifierStatus,
)


_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_HEX_PATTERN = re.compile(r"^0x[0-9a-fA-F]+$")
_MAX_FIELD_OFFSET = 0xFFFF
_MAX_SAMPLE_READS = 20
_MAX_TRANSACTION_READS = 40


class ComboSignalProfileErrorReason(str, Enum):
    UNAVAILABLE = "Profile unavailable"
    MALFORMED = "Malformed JSON or value"
    UNKNOWN_FIELD = "Unknown field"
    MISSING_FIELD = "Missing field"
    DUPLICATE_FIELD = "Duplicate field"
    UNSUPPORTED_VERSION = "Unsupported version"
    RANGE_INVALID = "Value outside accepted range"
    CROSS_FIELD_INVALID = "Candidate offsets are not one adjacent pair"


class ComboSignalCandidateProfileFormatError(ValueError):
    """Strict candidate-profile rejection with a fixed reason category."""

    def __init__(self, reason: ComboSignalProfileErrorReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class ComboSignalCandidateProfile:
    """Exact-build metadata for one adjacent pair of signed candidate bytes."""

    format_version: int
    label: str
    build_executable_sha256: str
    candidate_a_offset: int
    candidate_b_offset: int

    @classmethod
    def load(cls, path: Path) -> "ComboSignalCandidateProfile":
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ComboSignalCandidateProfileFormatError(
                ComboSignalProfileErrorReason.UNAVAILABLE
            ) from exc
        try:
            raw = json.loads(text, object_pairs_hook=_strict_object)
        except ComboSignalCandidateProfileFormatError:
            raise
        except (json.JSONDecodeError, UnicodeError, ValueError, TypeError) as exc:
            raise ComboSignalCandidateProfileFormatError(
                ComboSignalProfileErrorReason.MALFORMED
            ) from exc
        if not isinstance(raw, dict):
            raise ComboSignalCandidateProfileFormatError(
                ComboSignalProfileErrorReason.MALFORMED
            )
        return cls.parse(raw)

    @classmethod
    def parse(cls, raw: Mapping[str, object]) -> "ComboSignalCandidateProfile":
        required = {
            "format_version",
            "label",
            "build_executable_sha256",
            "candidate_a_offset",
            "candidate_b_offset",
        }
        _require_exact_fields(raw, required)
        version = _integer(raw["format_version"])
        if version != 1:
            raise ComboSignalCandidateProfileFormatError(
                ComboSignalProfileErrorReason.UNSUPPORTED_VERSION
            )
        label = raw["label"]
        if not isinstance(label, str) or not label.strip() or len(label) > 128:
            raise ComboSignalCandidateProfileFormatError(
                ComboSignalProfileErrorReason.MALFORMED
            )
        digest = raw["build_executable_sha256"]
        if not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(
            digest.lower()
        ):
            raise ComboSignalCandidateProfileFormatError(
                ComboSignalProfileErrorReason.MALFORMED
            )
        candidate_a_offset = _hex_range(
            raw["candidate_a_offset"], 1, _MAX_FIELD_OFFSET - 1
        )
        candidate_b_offset = _hex_range(
            raw["candidate_b_offset"], 2, _MAX_FIELD_OFFSET
        )
        if candidate_b_offset != candidate_a_offset + 1:
            raise ComboSignalCandidateProfileFormatError(
                ComboSignalProfileErrorReason.CROSS_FIELD_INVALID
            )
        return cls(
            version,
            label.strip(),
            digest.lower(),
            candidate_a_offset,
            candidate_b_offset,
        )


@dataclass(frozen=True)
class _CandidateSample:
    proof: object
    candidate_a: int
    candidate_b: int


class _CandidateStopped(RuntimeError):
    def __init__(self, result: ComboSignalCandidateResult) -> None:
        super().__init__(result.reason.value)
        self.result = result


ReaderFactory = Callable[[BuildValidationSession], MemoryReader]


def observe_combo_signal_candidates(
    session: BuildValidationSession,
    read_path_verification: ReadPathVerificationResult,
    active_profile: ActiveSlotObservationProfile,
    combo_profile: ComboVerifierProfile,
    signal_profile: ComboSignalCandidateProfile,
    reader_factory: ReaderFactory = ValidatedProcessMemoryReader,
) -> ComboSignalCandidateResult:
    """Run two complete 3E-A proofs plus one candidate read per sample."""

    combo_failure = _prerequisite_failure(
        session, read_path_verification, active_profile, combo_profile
    )
    if combo_failure is not None:
        return _from_verifier_failure(combo_failure.status, combo_failure.reason)
    if session.result.executable_sha256 != signal_profile.build_executable_sha256:
        return _failure(
            ComboSignalCandidateStatus.REFUSED,
            ComboSignalCandidateReason.SIGNAL_PROFILE_MISMATCH,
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
        first = _read_candidate_sample(
            reader,
            identity.module_base,
            active_profile,
            combo_profile,
            signal_profile,
        )
        reader.begin_sample()
        second = _read_candidate_sample(
            reader,
            identity.module_base,
            active_profile,
            combo_profile,
            signal_profile,
        )
    except _ObservationStopped:
        return _failure(
            ComboSignalCandidateStatus.UNAVAILABLE,
            ComboSignalCandidateReason.ACTIVE_EVIDENCE_UNAVAILABLE,
        )
    except _CandidateStopped as stopped:
        return stopped.result
    except _VerifierStopped as stopped:
        return _from_verifier_failure(stopped.result.status, stopped.result.reason)
    except Exception:
        return _failure(
            ComboSignalCandidateStatus.ERROR,
            ComboSignalCandidateReason.UNEXPECTED_FAILURE,
        )

    proof_change = _categorize_sample_change(first.proof, second.proof)
    if proof_change is not None and proof_change is not ComboSampleChange.POOL_STATE_CHANGED:
        return _failure(
            ComboSignalCandidateStatus.UNAVAILABLE,
            ComboSignalCandidateReason.AUTHORITATIVE_EVIDENCE_CHANGED,
            ComboSampleStability.CHANGED,
        )
    if (
        first.candidate_a != second.candidate_a
        or first.candidate_b != second.candidate_b
    ):
        return _failure(
            ComboSignalCandidateStatus.UNAVAILABLE,
            ComboSignalCandidateReason.CANDIDATES_CHANGED,
            ComboSampleStability.CHANGED,
        )
    return ComboSignalCandidateResult(
        ComboSignalCandidateStatus.OBSERVED,
        ComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
        ComboSampleStability.STABLE,
        first.candidate_a,
        first.candidate_b,
    )


def _read_candidate_sample(
    reader: _BudgetedReader,
    module_base: int,
    active_profile: ActiveSlotObservationProfile,
    combo_profile: ComboVerifierProfile,
    signal_profile: ComboSignalCandidateProfile,
) -> _CandidateSample:
    proof = _read_sample(reader, module_base, active_profile, combo_profile)
    if (
        proof.class_relation is not ComboClassRelation.EXPECTED
        or proof.ownership_relation is not ComboOwnershipRelation.ACTIVE_MEMBER
    ):
        raise _CandidateStopped(_failure(
            ComboSignalCandidateStatus.REFUSED,
            ComboSignalCandidateReason.COMPONENT_PROOF_FAILED,
        ))
    address = _checked_add(proof.component, signal_profile.candidate_a_offset)
    result = reader.read(address, 2)
    if result.state is MemoryReadState.SUCCESS and len(result.data) == 2:
        return _CandidateSample(
            proof,
            int.from_bytes(result.data[:1], "little", signed=True),
            int.from_bytes(result.data[1:], "little", signed=True),
        )
    if result.reason is MemoryReadReason.PARTIAL_READ or (
        result.state is MemoryReadState.SUCCESS and len(result.data) != 2
    ):
        raise _CandidateStopped(_failure(
            ComboSignalCandidateStatus.UNAVAILABLE,
            ComboSignalCandidateReason.CANDIDATE_READ_INCOMPLETE,
        ))
    if result.state is MemoryReadState.REFUSED:
        raise _CandidateStopped(_failure(
            ComboSignalCandidateStatus.REFUSED,
            ComboSignalCandidateReason.CANDIDATE_READ_REFUSED,
        ))
    raise _CandidateStopped(_failure(
        ComboSignalCandidateStatus.ERROR,
        ComboSignalCandidateReason.BACKEND_FAILURE,
    ))


def _from_verifier_failure(
    status: ComboVerifierStatus,
    reason: ComboVerifierReason,
) -> ComboSignalCandidateResult:
    if reason is ComboVerifierReason.READ_CEILING:
        candidate_reason = ComboSignalCandidateReason.READ_CEILING
    elif reason is ComboVerifierReason.ARITHMETIC_INVALID:
        candidate_reason = ComboSignalCandidateReason.ARITHMETIC_INVALID
    elif reason is ComboVerifierReason.READ_INCOMPLETE:
        candidate_reason = ComboSignalCandidateReason.COMPONENT_PROOF_INCOMPLETE
    elif reason in (
        ComboVerifierReason.BACKEND_FAILURE,
        ComboVerifierReason.UNEXPECTED_FAILURE,
    ):
        candidate_reason = ComboSignalCandidateReason.BACKEND_FAILURE
    elif reason in (
        ComboVerifierReason.BUILD_NOT_VALIDATED,
        ComboVerifierReason.READ_PATH_NOT_VERIFIED,
        ComboVerifierReason.HANDLE_UNAVAILABLE,
        ComboVerifierReason.MODULE_BASE_UNAVAILABLE,
        ComboVerifierReason.ACTIVE_PROFILE_MISMATCH,
        ComboVerifierReason.COMBO_PROFILE_MISMATCH,
    ):
        candidate_reason = ComboSignalCandidateReason.PREREQUISITE_FAILED
    else:
        candidate_reason = ComboSignalCandidateReason.COMPONENT_PROOF_FAILED
    candidate_status = {
        ComboVerifierStatus.ERROR: ComboSignalCandidateStatus.ERROR,
        ComboVerifierStatus.UNAVAILABLE: ComboSignalCandidateStatus.UNAVAILABLE,
    }.get(status, ComboSignalCandidateStatus.REFUSED)
    return _failure(candidate_status, candidate_reason)


def _failure(
    status: ComboSignalCandidateStatus,
    reason: ComboSignalCandidateReason,
    stability: ComboSampleStability = ComboSampleStability.NOT_OBSERVED,
) -> ComboSignalCandidateResult:
    return ComboSignalCandidateResult(status, reason, stability, None, None)


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ComboSignalCandidateProfileFormatError(
                ComboSignalProfileErrorReason.DUPLICATE_FIELD
            )
        result[key] = value
    return result


def _require_exact_fields(raw: Mapping[str, object], required: set[str]) -> None:
    if any(not isinstance(name, str) or name not in required for name in raw):
        raise ComboSignalCandidateProfileFormatError(
            ComboSignalProfileErrorReason.UNKNOWN_FIELD
        )
    if required.difference(raw):
        raise ComboSignalCandidateProfileFormatError(
            ComboSignalProfileErrorReason.MISSING_FIELD
        )


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ComboSignalCandidateProfileFormatError(
            ComboSignalProfileErrorReason.MALFORMED
        )
    return value


def _hex_range(value: object, minimum: int, maximum: int) -> int:
    if not isinstance(value, str) or not _HEX_PATTERN.fullmatch(value):
        raise ComboSignalCandidateProfileFormatError(
            ComboSignalProfileErrorReason.MALFORMED
        )
    parsed = int(value, 16)
    if not minimum <= parsed <= maximum:
        raise ComboSignalCandidateProfileFormatError(
            ComboSignalProfileErrorReason.RANGE_INVALID
        )
    return parsed
