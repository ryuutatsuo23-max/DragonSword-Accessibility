"""One-shot, fail-closed observation of active-member target-lock presence.

The implementation reuses the complete Milestone 3C active-party resolver for
each sample, reads only that resolved party member's target chain, and keeps all
pointer values and raw bytes inside this module boundary.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import re

from dragonsword_accessibility.memory.active_slot import (
    _ActiveSlotFailureKind,
    ActiveSlotObservationProfile,
    _ObservationStopped,
    _active_slot_prerequisite_failure_detail,
    _checked_add,
    _read_resolved_active_party_sample,
    _valid_pointer,
)
from dragonsword_accessibility.memory.build_validation import BuildValidationSession
from dragonsword_accessibility.memory.read_path import ReadPathVerificationResult
from dragonsword_accessibility.memory.reader import (
    MemoryReader,
    MemoryReadReason,
    MemoryReadState,
    ValidatedProcessMemoryReader,
)
from dragonsword_accessibility.models import (
    TargetLockObservationReason,
    TargetLockObservationResult,
    TargetLockObservationState,
)


_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_HEX_PATTERN = re.compile(r"^0x[0-9a-fA-F]+$")
_MAX_FIELD_OFFSET = 0xFFFF
_POINTER_SIZE = 8
_OFFSET_NAMES = (
    "field_character_targeting_component_v2",
    "targeting_component_lock_on_target",
)


class TargetObservationProfileFormatError(ValueError):
    """Raised when build-specific target metadata is not trustworthy."""


@dataclass(frozen=True)
class TargetObservationOffsets:
    field_character_targeting_component_v2: int
    targeting_component_lock_on_target: int


@dataclass(frozen=True)
class TargetObservationProfile:
    """Strict SHA-256-bound metadata for target-lock presence only."""

    format_version: int
    label: str
    build_executable_sha256: str
    offsets: TargetObservationOffsets

    @classmethod
    def load(cls, path: Path) -> "TargetObservationProfile":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise TargetObservationProfileFormatError(
                f"Could not read target-observation profile: {exc}"
            ) from exc
        if not isinstance(raw, dict):
            raise TargetObservationProfileFormatError(
                "Target-observation profile root must be an object."
            )
        return cls.parse(raw)

    @classmethod
    def parse(cls, raw: Mapping[str, object]) -> "TargetObservationProfile":
        required = {"format_version", "build_executable_sha256", "offsets"}
        allowed = required | {"label"}
        _require_exact_fields(raw, required, allowed, "Target-observation profile")
        version = raw["format_version"]
        if isinstance(version, bool) or not isinstance(version, int) or version != 1:
            raise TargetObservationProfileFormatError(
                "Unsupported target-observation profile format version."
            )
        digest = raw["build_executable_sha256"]
        if not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(
            digest.lower()
        ):
            raise TargetObservationProfileFormatError(
                "Target-observation profile build_executable_sha256 must be a "
                "64-character hex digest."
            )
        label = raw.get("label", "Target-lock observation")
        if not isinstance(label, str) or not label.strip():
            raise TargetObservationProfileFormatError(
                "Target-observation profile label must be non-empty text."
            )
        offsets_raw = raw["offsets"]
        if not isinstance(offsets_raw, dict):
            raise TargetObservationProfileFormatError(
                "Target-observation profile offsets must be an object."
            )
        offset_fields = set(_OFFSET_NAMES)
        _require_exact_fields(
            offsets_raw, offset_fields, offset_fields, "Target-observation offsets"
        )
        parsed_offsets = {
            name: _parse_hex_offset(offsets_raw[name], name) for name in _OFFSET_NAMES
        }
        if len(set(parsed_offsets.values())) != len(parsed_offsets):
            raise TargetObservationProfileFormatError(
                "Target-observation offsets must be distinct."
            )
        return cls(
            format_version=1,
            label=label.strip(),
            build_executable_sha256=digest.lower(),
            offsets=TargetObservationOffsets(**parsed_offsets),
        )


@dataclass(frozen=True)
class _TargetSample:
    active_raw: object
    active_slot: int
    active_party_member: int
    targeting_component: int
    lock_on_target: int


class _TargetObservationStopped(RuntimeError):
    def __init__(self, result: TargetLockObservationResult) -> None:
        super().__init__(result.reason)
        self.result = result


ReaderFactory = Callable[[BuildValidationSession], MemoryReader]


def observe_target_lock(
    session: BuildValidationSession,
    read_path_verification: ReadPathVerificationResult,
    active_slot_profile: ActiveSlotObservationProfile,
    target_profile: TargetObservationProfile,
    reader_factory: ReaderFactory = ValidatedProcessMemoryReader,
) -> TargetLockObservationResult:
    """Perform one bounded transaction containing two complete samples."""

    active_failure = _active_slot_prerequisite_failure_detail(
        session, read_path_verification, active_slot_profile
    )
    if active_failure is not None:
        return _from_active_slot_failure(
            active_failure.result.reason, active_failure.kind
        )
    if (
        session.result.executable_sha256 is None
        or session.result.executable_sha256
        != target_profile.build_executable_sha256
    ):
        return _refused(
            "The target-observation profile is not bound to the validated "
            "executable build.",
            TargetLockObservationReason.BUILD_OR_PROFILE_REFUSED,
        )
    identity = session.result.identity
    if identity is None or identity.module_base is None:
        return _refused(
            "The validated runtime identity has no usable main-module base.",
            TargetLockObservationReason.BUILD_OR_PROFILE_REFUSED,
        )

    try:
        reader = reader_factory(session)
        first = _read_target_sample(
            reader, identity.module_base, active_slot_profile, target_profile
        )
        second = _read_target_sample(
            reader, identity.module_base, active_slot_profile, target_profile
        )
    except _ObservationStopped as stopped:
        return _from_active_slot_failure(stopped.result.reason, stopped.kind)
    except _TargetObservationStopped as stopped:
        return stopped.result
    except Exception:
        return _error(
            "The target-lock observation transaction failed unexpectedly.",
            TargetLockObservationReason.UNEXPECTED_ERROR,
        )

    if (
        first.active_raw,
        first.active_slot,
        first.active_party_member,
    ) != (
        second.active_raw,
        second.active_slot,
        second.active_party_member,
    ):
        return _unavailable(
            "The active-party or target-lock evidence changed during the bounded "
            "transaction.",
            TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED,
        )
    if (
        first.targeting_component,
        first.lock_on_target,
    ) != (
        second.targeting_component,
        second.lock_on_target,
    ):
        return _unavailable(
            "The active-party or target-lock evidence changed during the bounded "
            "transaction.",
            TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
        )
    if first.lock_on_target:
        return TargetLockObservationResult(
            status=TargetLockObservationState.OBSERVED,
            target_present=True,
            evidence="Two complete samples agreed on one stable non-null target.",
            reason="This diagnostic does not identify or classify the target.",
            reason_code=TargetLockObservationReason.TARGET_PRESENT,
        )
    return TargetLockObservationResult(
        status=TargetLockObservationState.OBSERVED,
        target_present=False,
        evidence=(
            "Two complete samples agreed on a stable active targeting component "
            "with no target."
        ),
        reason="This diagnostic is not authoritative combat state.",
        reason_code=TargetLockObservationReason.TARGET_ABSENT,
    )


def _read_target_sample(
    reader: MemoryReader,
    module_base: int,
    active_slot_profile: ActiveSlotObservationProfile,
    target_profile: TargetObservationProfile,
) -> _TargetSample:
    active = _read_resolved_active_party_sample(
        reader, module_base, active_slot_profile
    )
    offsets = target_profile.offsets
    component = _read_pointer(
        reader,
        _checked_add(
            active.active_party_member,
            offsets.field_character_targeting_component_v2,
        ),
        allow_null=False,
        null_reason="The active party member has no usable targeting component.",
    )
    target = _read_pointer(
        reader,
        _checked_add(component, offsets.targeting_component_lock_on_target),
        allow_null=True,
        null_reason="",
    )
    return _TargetSample(
        active_raw=active.raw,
        active_slot=active.active_slot,
        active_party_member=active.active_party_member,
        targeting_component=component,
        lock_on_target=target,
    )


def _read_pointer(
    reader: MemoryReader,
    address: int,
    *,
    allow_null: bool,
    null_reason: str,
) -> int:
    result = reader.read(address, _POINTER_SIZE)
    if result.state is MemoryReadState.SUCCESS:
        value = int.from_bytes(result.data, "little", signed=False)
        if value == 0 and allow_null:
            return 0
        if not _valid_pointer(value):
            reason = null_reason or (
                "The target pointer was not a usable object reference."
            )
            raise _TargetObservationStopped(
                _unavailable(
                    reason,
                    TargetLockObservationReason.POINTER_OR_COMPONENT_UNAVAILABLE,
                )
            )
        return value
    if result.reason is MemoryReadReason.PARTIAL_READ:
        raise _TargetObservationStopped(
            _unavailable(
                "A required target-lock read was incomplete.",
                TargetLockObservationReason.PARTIAL_READ,
            )
        )
    if result.state is MemoryReadState.REFUSED:
        raise _TargetObservationStopped(
            _refused(
                "The bounded reader refused a required target-lock read.",
                TargetLockObservationReason.READER_REFUSED,
            )
        )
    raise _TargetObservationStopped(
        _error(
            "The read-only backend could not complete the target-lock transaction.",
            TargetLockObservationReason.BACKEND_ERROR,
        )
    )


def _parse_hex_offset(value: object, name: str) -> int:
    if not isinstance(value, str) or not _HEX_PATTERN.fullmatch(value):
        raise TargetObservationProfileFormatError(
            f"Target-observation profile {name} must be hexadecimal text beginning "
            "with 0x."
        )
    parsed = int(value, 16)
    if parsed <= 0 or parsed > _MAX_FIELD_OFFSET:
        raise TargetObservationProfileFormatError(
            f"Target-observation profile {name} is outside its accepted range."
        )
    return parsed


def _require_exact_fields(
    raw: Mapping[str, object],
    required: set[str],
    allowed: set[str],
    label: str,
) -> None:
    unknown = sorted(str(name) for name in raw if name not in allowed)
    if unknown:
        raise TargetObservationProfileFormatError(
            f"{label} contains unknown fields: {', '.join(unknown)}."
        )
    missing = sorted(required.difference(raw))
    if missing:
        raise TargetObservationProfileFormatError(
            f"{label} is missing required fields: {', '.join(missing)}."
        )


def _from_active_slot_failure(
    reason: str, kind: _ActiveSlotFailureKind
) -> TargetLockObservationResult:
    reason_codes = {
        _ActiveSlotFailureKind.SEMANTIC_UNAVAILABLE: (
            TargetLockObservationState.UNAVAILABLE,
            TargetLockObservationReason.OBSERVATION_UNAVAILABLE,
        ),
        _ActiveSlotFailureKind.PARTIAL_READ: (
            TargetLockObservationState.UNAVAILABLE,
            TargetLockObservationReason.PARTIAL_READ,
        ),
        _ActiveSlotFailureKind.POINTER_OR_COMPONENT_UNAVAILABLE: (
            TargetLockObservationState.UNAVAILABLE,
            TargetLockObservationReason.POINTER_OR_COMPONENT_UNAVAILABLE,
        ),
        _ActiveSlotFailureKind.PREREQUISITE_REFUSED: (
            TargetLockObservationState.REFUSED,
            TargetLockObservationReason.PREREQUISITE_REFUSED,
        ),
        _ActiveSlotFailureKind.READER_REFUSED: (
            TargetLockObservationState.REFUSED,
            TargetLockObservationReason.READER_REFUSED,
        ),
        _ActiveSlotFailureKind.BUILD_OR_PROFILE_REFUSED: (
            TargetLockObservationState.REFUSED,
            TargetLockObservationReason.BUILD_OR_PROFILE_REFUSED,
        ),
        _ActiveSlotFailureKind.BACKEND_ERROR: (
            TargetLockObservationState.ERROR,
            TargetLockObservationReason.BACKEND_ERROR,
        ),
    }
    state, reason_code = reason_codes[kind]
    if state is TargetLockObservationState.UNAVAILABLE:
        return _unavailable(reason, reason_code)
    if state is TargetLockObservationState.ERROR:
        return _error(reason, reason_code)
    return _refused(reason, reason_code)


def _unavailable(
    reason: str, reason_code: TargetLockObservationReason
) -> TargetLockObservationResult:
    return TargetLockObservationResult(
        TargetLockObservationState.UNAVAILABLE,
        None,
        "The bounded samples did not produce stable target-lock evidence.",
        reason,
        reason_code,
    )


def _refused(
    reason: str, reason_code: TargetLockObservationReason
) -> TargetLockObservationResult:
    return TargetLockObservationResult(
        TargetLockObservationState.REFUSED,
        None,
        "No target-lock state was accepted.",
        reason,
        reason_code,
    )


def _error(
    reason: str, reason_code: TargetLockObservationReason
) -> TargetLockObservationResult:
    return TargetLockObservationResult(
        TargetLockObservationState.ERROR,
        None,
        "No target-lock state was accepted.",
        reason,
        reason_code,
    )
