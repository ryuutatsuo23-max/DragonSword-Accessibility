"""Bounded prerequisite verification for the active member's combo component.

Each of two sequential samples independently reuses the complete Milestone 3C
active-party resolver, then reads only UObject/FName evidence needed to verify
the immediate component owner and class. All addresses, bytes, names, indices,
and allocator evidence remain private to this module.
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
    _active_slot_prerequisite_failure,
    _read_resolved_active_party_sample,
    _valid_pointer,
)
from dragonsword_accessibility.memory.build_validation import BuildValidationSession
from dragonsword_accessibility.memory.read_path import ReadPathVerificationResult
from dragonsword_accessibility.memory.reader import (
    MAX_ADDRESS,
    MemoryReader,
    MemoryReadReason,
    MemoryReadResult,
    MemoryReadState,
    ValidatedProcessMemoryReader,
)
from dragonsword_accessibility.models import (
    ActiveSlotObservationState,
    ComboClassRelation,
    ComboGeometryState,
    ComboOwnershipRelation,
    ComboSampleChange,
    ComboSampleStability,
    ComboVerifierReason,
    ComboVerifierResult,
    ComboVerifierStatus,
)


_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_HEX_PATTERN = re.compile(r"^0x[0-9a-fA-F]+$")
_IDENTIFIER_PATTERN = re.compile(rb"^[A-Za-z_][A-Za-z0-9_]*$")
_EXPECTED_CLASS_NAME = "DsPCComboComponent"
_POINTER_SIZE = 8
_MAX_FIELD_OFFSET = 0xFFFF
_MAX_RVA = (1 << 32) - 1
_MAX_BLOCK = 8190
_MAX_BLOCK_BYTES = 0x20000
_MAX_NAME_LENGTH = 64
_MAX_SAMPLE_READS = 19
_MAX_TRANSACTION_READS = 38
_MIN_ADDRESS = 0x10000
_MAX_ADDRESS = 0x00007FFFFFFFFFFF
# The fixed 3C chain reaches the active member at depth six. This verifier adds
# exactly the component and its class, and never follows another UObject link.
_ACTIVE_MEMBER_POINTER_DEPTH = 6
_COMPONENT_POINTER_DEPTH = 7
_CLASS_POINTER_DEPTH = 8
_MAX_DATA_POINTER_DEPTH = 8


class ComboProfileErrorReason(str, Enum):
    UNAVAILABLE = "Profile unavailable"
    MALFORMED = "Malformed JSON or value"
    UNKNOWN_FIELD = "Unknown field"
    MISSING_FIELD = "Missing field"
    DUPLICATE_FIELD = "Duplicate field"
    UNSUPPORTED_VERSION = "Unsupported version"
    RANGE_INVALID = "Value outside accepted range"
    CROSS_FIELD_INVALID = "Unsupported or inconsistent geometry"


class ComboVerifierProfileFormatError(ValueError):
    """Strict candidate-profile rejection with a fixed reason category."""

    def __init__(self, reason: ComboProfileErrorReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class UObjectGeometry:
    class_private_offset: int
    name_private_offset: int
    outer_private_offset: int


@dataclass(frozen=True)
class FNameGeometry:
    size: int
    comparison_index_offset: int
    number_offset: int


@dataclass(frozen=True)
class FNamePoolGeometry:
    gnames_rva: int
    current_block_offset: int
    current_byte_cursor_offset: int
    blocks_offset: int
    block_offset_bits: int


@dataclass(frozen=True)
class FNameEntryGeometry:
    stride: int
    header_offset: int
    length_shift: int
    length_mask: int
    wide_mask: int
    payload_gap: int


@dataclass(frozen=True)
class ComboVerifierProfile:
    format_version: int
    label: str
    build_executable_sha256: str
    combo_component_offset: int
    expected_class_name: str
    uobject: UObjectGeometry
    fname: FNameGeometry
    pool: FNamePoolGeometry
    entry: FNameEntryGeometry

    @classmethod
    def load(cls, path: Path) -> "ComboVerifierProfile":
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ComboVerifierProfileFormatError(
                ComboProfileErrorReason.UNAVAILABLE
            ) from exc
        try:
            raw = json.loads(text, object_pairs_hook=_strict_object)
        except ComboVerifierProfileFormatError:
            raise
        except (json.JSONDecodeError, UnicodeError, ValueError, TypeError) as exc:
            raise ComboVerifierProfileFormatError(
                ComboProfileErrorReason.MALFORMED
            ) from exc
        if not isinstance(raw, dict):
            raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MALFORMED)
        return cls.parse(raw)

    @classmethod
    def parse(cls, raw: Mapping[str, object]) -> "ComboVerifierProfile":
        root_fields = {
            "format_version",
            "label",
            "build_executable_sha256",
            "combo_component_offset",
            "expected_class_name",
            "uobject",
            "fname",
            "pool",
            "entry",
        }
        _require_exact_fields(raw, root_fields)
        version = _integer(raw["format_version"])
        if version != 1:
            raise ComboVerifierProfileFormatError(
                ComboProfileErrorReason.UNSUPPORTED_VERSION
            )
        label = raw["label"]
        if not isinstance(label, str) or not label.strip() or len(label) > 128:
            raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MALFORMED)
        digest = raw["build_executable_sha256"]
        if not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(
            digest.lower()
        ):
            raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MALFORMED)
        expected_name = raw["expected_class_name"]
        if not isinstance(expected_name, str):
            raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MALFORMED)
        try:
            expected_bytes = expected_name.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ComboVerifierProfileFormatError(
                ComboProfileErrorReason.MALFORMED
            ) from exc
        if (
            not 1 <= len(expected_bytes) <= _MAX_NAME_LENGTH
            or not _IDENTIFIER_PATTERN.fullmatch(expected_bytes)
        ):
            raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MALFORMED)

        uobject_raw = _nested(
            raw["uobject"],
            {"class_private_offset", "name_private_offset", "outer_private_offset"},
        )
        fname_raw = _nested(
            raw["fname"], {"size", "comparison_index_offset", "number_offset"}
        )
        pool_raw = _nested(
            raw["pool"],
            {
                "gnames_rva",
                "current_block_offset",
                "current_byte_cursor_offset",
                "blocks_offset",
                "block_offset_bits",
            },
        )
        entry_raw = _nested(
            raw["entry"],
            {
                "stride",
                "header_offset",
                "length_shift",
                "length_mask",
                "wide_mask",
                "payload_gap",
            },
        )
        uobject = UObjectGeometry(
            *(
                _hex_range(uobject_raw[name], 0, _MAX_FIELD_OFFSET)
                for name in (
                    "class_private_offset",
                    "name_private_offset",
                    "outer_private_offset",
                )
            )
        )
        fname = FNameGeometry(
            _hex_range(fname_raw["size"], 1, 0x40),
            _hex_range(fname_raw["comparison_index_offset"], 0, 0x3F),
            _hex_range(fname_raw["number_offset"], 0, 0x3F),
        )
        pool = FNamePoolGeometry(
            _hex_range(pool_raw["gnames_rva"], 1, _MAX_RVA),
            _hex_range(pool_raw["current_block_offset"], 0, _MAX_FIELD_OFFSET),
            _hex_range(
                pool_raw["current_byte_cursor_offset"], 0, _MAX_FIELD_OFFSET
            ),
            _hex_range(pool_raw["blocks_offset"], 0, _MAX_FIELD_OFFSET),
            _integer_range(pool_raw["block_offset_bits"], 1, 31),
        )
        entry = FNameEntryGeometry(
            _integer_range(entry_raw["stride"], 1, 8),
            _integer_range(entry_raw["header_offset"], 0, 8),
            _integer_range(entry_raw["length_shift"], 1, 15),
            _hex_range(entry_raw["length_mask"], 1, 0xFFFF),
            _hex_range(entry_raw["wide_mask"], 1, 0xFFFF),
            _integer_range(entry_raw["payload_gap"], 0, 8),
        )
        component_offset = _hex_range(
            raw["combo_component_offset"], 1, _MAX_FIELD_OFFSET
        )

        if (
            component_offset % _POINTER_SIZE
            or expected_name != _EXPECTED_CLASS_NAME
            or uobject != UObjectGeometry(0x10, 0x18, 0x20)
            or fname != FNameGeometry(8, 0, 4)
            or pool.current_byte_cursor_offset != pool.current_block_offset + 4
            or pool.blocks_offset < pool.current_block_offset + 8
            or pool.blocks_offset % _POINTER_SIZE
            or pool.block_offset_bits != 16
            or entry != FNameEntryGeometry(2, 0, 6, 0x3FF, 0x1, 0)
        ):
            raise ComboVerifierProfileFormatError(
                ComboProfileErrorReason.CROSS_FIELD_INVALID
            )
        return cls(
            version,
            label.strip(),
            digest.lower(),
            component_offset,
            expected_name,
            uobject,
            fname,
            pool,
            entry,
        )


@dataclass(frozen=True)
class _ComboSample:
    active_evidence: object
    active_slot: int
    active_member: int
    component: int
    component_fname: bytes
    class_pointer: int
    immediate_outer: int
    comparison_index: int
    number: int
    current_block: int
    current_cursor: int
    current_block_pointer: int
    name_block_pointer: int
    entry_header: int
    class_name: str
    class_relation: ComboClassRelation
    ownership_relation: ComboOwnershipRelation


@dataclass(frozen=True)
class _MemberComboProof:
    """Private proof for exactly one profile-selected party member."""

    component: int
    component_fname: bytes
    class_pointer: int
    immediate_outer: int
    comparison_index: int
    number: int
    current_block: int
    current_cursor: int
    current_block_pointer: int
    name_block_pointer: int
    entry_header: int
    class_name: str
    class_relation: ComboClassRelation
    ownership_relation: ComboOwnershipRelation


class _VerifierStopped(RuntimeError):
    def __init__(self, result: ComboVerifierResult) -> None:
        super().__init__(result.reason.value)
        self.result = result


class _BudgetedReader:
    """Refuse before a sample or transaction could exceed its hard ceiling."""

    def __init__(
        self,
        reader: MemoryReader,
        *,
        max_sample_reads: int = _MAX_SAMPLE_READS,
        max_transaction_reads: int = _MAX_TRANSACTION_READS,
    ) -> None:
        self._reader = reader
        self._max_sample_reads = max_sample_reads
        self._max_transaction_reads = max_transaction_reads
        self.total_reads = 0
        self.sample_reads = 0

    def begin_sample(self) -> None:
        self.sample_reads = 0

    def read(self, address: int, length: int) -> MemoryReadResult:
        if (
            self.sample_reads >= self._max_sample_reads
            or self.total_reads >= self._max_transaction_reads
        ):
            raise _VerifierStopped(_failure(
                ComboVerifierStatus.REFUSED,
                ComboVerifierReason.READ_CEILING,
            ))
        self.sample_reads += 1
        self.total_reads += 1
        return self._reader.read(address, length)


ReaderFactory = Callable[[BuildValidationSession], MemoryReader]


def verify_active_combo_component(
    session: BuildValidationSession,
    read_path_verification: ReadPathVerificationResult,
    active_profile: ActiveSlotObservationProfile,
    combo_profile: ComboVerifierProfile,
    reader_factory: ReaderFactory = ValidatedProcessMemoryReader,
) -> ComboVerifierResult:
    """Perform two complete sequential samples, with at most 38 reads total."""

    failure = _prerequisite_failure(
        session, read_path_verification, active_profile, combo_profile
    )
    if failure is not None:
        return failure
    identity = session.result.identity
    assert identity is not None and identity.module_base is not None

    try:
        reader = _BudgetedReader(reader_factory(session))
        reader.begin_sample()
        first = _read_sample(
            reader, identity.module_base, active_profile, combo_profile
        )
        reader.begin_sample()
        second = _read_sample(
            reader, identity.module_base, active_profile, combo_profile
        )
    except _ObservationStopped as stopped:
        return _from_active_failure(stopped.result.status)
    except _VerifierStopped as stopped:
        return stopped.result
    except Exception:
        return _failure(
            ComboVerifierStatus.ERROR,
            ComboVerifierReason.UNEXPECTED_FAILURE,
        )

    sample_change = _categorize_sample_change(first, second)
    if (
        sample_change is not None
        and sample_change is not ComboSampleChange.POOL_STATE_CHANGED
    ):
        return ComboVerifierResult(
            ComboVerifierStatus.UNAVAILABLE,
            ComboClassRelation.UNAVAILABLE,
            ComboOwnershipRelation.UNAVAILABLE,
            ComboGeometryState.UNAVAILABLE,
            ComboSampleStability.CHANGED,
            sample_change,
            ComboVerifierReason.SAMPLES_CHANGED,
        )
    sample_stability = (
        ComboSampleStability.CHANGED
        if sample_change is not None
        else ComboSampleStability.STABLE
    )
    if first.ownership_relation is ComboOwnershipRelation.DIFFERENT:
        return ComboVerifierResult(
            ComboVerifierStatus.DIFFERENT,
            first.class_relation,
            ComboOwnershipRelation.DIFFERENT,
            ComboGeometryState.VALIDATED,
            sample_stability,
            sample_change,
            ComboVerifierReason.OWNERSHIP_DIFFERENT,
        )
    if first.class_relation is ComboClassRelation.DIFFERENT:
        return ComboVerifierResult(
            ComboVerifierStatus.DIFFERENT,
            ComboClassRelation.DIFFERENT,
            ComboOwnershipRelation.ACTIVE_MEMBER,
            ComboGeometryState.VALIDATED,
            sample_stability,
            sample_change,
            ComboVerifierReason.DIFFERENT_CLASS,
        )
    return ComboVerifierResult(
        ComboVerifierStatus.CONFIRMED,
        ComboClassRelation.EXPECTED,
        ComboOwnershipRelation.ACTIVE_MEMBER,
        ComboGeometryState.VALIDATED,
        sample_stability,
        sample_change,
        ComboVerifierReason.EXPECTED_CLASS,
    )


def _categorize_sample_change(
    first: _ComboSample,
    second: _ComboSample,
) -> ComboSampleChange | None:
    """Collapse private sample differences to one sanitized category."""

    changes: set[ComboSampleChange] = set()
    if (
        first.active_evidence != second.active_evidence
        or first.active_slot != second.active_slot
        or first.active_member != second.active_member
    ):
        changes.add(ComboSampleChange.ACTIVE_PARTY_CHANGED)
    if first.component != second.component:
        changes.add(ComboSampleChange.COMPONENT_CHANGED)
    if (
        first.immediate_outer != second.immediate_outer
        or first.ownership_relation != second.ownership_relation
    ):
        changes.add(ComboSampleChange.OWNERSHIP_CHANGED)
    if first.class_pointer != second.class_pointer:
        changes.add(ComboSampleChange.CLASS_POINTER_CHANGED)
    if (
        first.comparison_index != second.comparison_index
        or first.number != second.number
    ):
        changes.add(ComboSampleChange.CLASS_FNAME_CHANGED)
    if (
        first.name_block_pointer != second.name_block_pointer
        or first.entry_header != second.entry_header
        or first.class_name != second.class_name
        or first.class_relation != second.class_relation
    ):
        changes.add(ComboSampleChange.FNAME_ENTRY_CHANGED)
    if (
        first.current_block != second.current_block
        or first.current_cursor != second.current_cursor
        or first.current_block_pointer != second.current_block_pointer
    ):
        changes.add(ComboSampleChange.POOL_STATE_CHANGED)
    # The component object's own FName bytes are already present in the fixed
    # header read but are not decoded by this verifier. A change remains
    # fail-closed without inventing a more specific public interpretation.
    if first.component_fname != second.component_fname:
        changes.add(ComboSampleChange.UNKNOWN)
    if not changes:
        return None
    if len(changes) > 1:
        return ComboSampleChange.MULTIPLE_CHANGED
    return next(iter(changes))


def _prerequisite_failure(
    session: BuildValidationSession,
    verification: ReadPathVerificationResult,
    active_profile: ActiveSlotObservationProfile,
    combo_profile: ComboVerifierProfile,
) -> ComboVerifierResult | None:
    active_failure = _active_slot_prerequisite_failure(
        session, verification, active_profile
    )
    if active_failure is not None:
        reason = {
            ActiveSlotObservationState.UNAVAILABLE: ComboVerifierReason.ACTIVE_EVIDENCE_UNAVAILABLE,
            ActiveSlotObservationState.ERROR: ComboVerifierReason.BACKEND_FAILURE,
        }.get(active_failure.status)
        if reason is None:
            if not session.result.accepted:
                reason = ComboVerifierReason.BUILD_NOT_VALIDATED
            elif not verification.verified:
                reason = ComboVerifierReason.READ_PATH_NOT_VERIFIED
            elif session.process is None or session.process.closed:
                reason = ComboVerifierReason.HANDLE_UNAVAILABLE
            elif (
                session.result.executable_sha256
                != active_profile.build_executable_sha256
            ):
                reason = ComboVerifierReason.ACTIVE_PROFILE_MISMATCH
            else:
                reason = ComboVerifierReason.MODULE_BASE_UNAVAILABLE
        return _failure(ComboVerifierStatus.REFUSED, reason)
    if (
        session.result.executable_sha256
        != combo_profile.build_executable_sha256
    ):
        return _failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.COMBO_PROFILE_MISMATCH,
        )
    return None


def _read_sample(
    reader: _BudgetedReader,
    module_base: int,
    active_profile: ActiveSlotObservationProfile,
    profile: ComboVerifierProfile,
) -> _ComboSample:
    active = _read_resolved_active_party_sample(reader, module_base, active_profile)
    proof = _read_member_combo_component_proof(
        reader,
        module_base,
        active.active_party_member,
        profile,
    )
    return _ComboSample(
        active.raw,
        active.active_slot,
        active.active_party_member,
        proof.component,
        proof.component_fname,
        proof.class_pointer,
        proof.immediate_outer,
        proof.comparison_index,
        proof.number,
        proof.current_block,
        proof.current_cursor,
        proof.current_block_pointer,
        proof.name_block_pointer,
        proof.entry_header,
        proof.class_name,
        proof.class_relation,
        proof.ownership_relation,
    )


def _read_member_combo_component_proof(
    reader: _BudgetedReader,
    module_base: int,
    member: int,
    profile: ComboVerifierProfile,
) -> _MemberComboProof:
    """Prove one exact member's component without resolving or caching party state."""

    if (
        _ACTIVE_MEMBER_POINTER_DEPTH >= _COMPONENT_POINTER_DEPTH
        or _COMPONENT_POINTER_DEPTH >= _CLASS_POINTER_DEPTH
        or _CLASS_POINTER_DEPTH > _MAX_DATA_POINTER_DEPTH
    ):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.POINTER_UNAVAILABLE,
        ))
    if not _valid_pointer(member):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.UNAVAILABLE,
            ComboVerifierReason.POINTER_UNAVAILABLE,
        ))
    component = _read_pointer(
        reader,
        _checked_add(member, profile.combo_component_offset),
    )
    component_header = _read_exact(
        reader,
        _checked_add(component, profile.uobject.class_private_offset),
        24,
    )
    class_pointer = int.from_bytes(component_header[:8], "little", signed=False)
    immediate_outer = int.from_bytes(component_header[16:24], "little", signed=False)
    if not _valid_pointer(class_pointer) or not _valid_pointer(immediate_outer):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.UNAVAILABLE,
            ComboVerifierReason.POINTER_UNAVAILABLE,
        ))
    ownership = (
        ComboOwnershipRelation.ACTIVE_MEMBER
        if immediate_outer == member
        else ComboOwnershipRelation.DIFFERENT
    )

    fname_bytes = _read_exact(
        reader,
        _checked_add(class_pointer, profile.uobject.name_private_offset),
        profile.fname.size,
    )
    comparison_end = _checked_add_small(
        profile.fname.comparison_index_offset, 4
    )
    number_end = _checked_add_small(profile.fname.number_offset, 4)
    comparison_index = int.from_bytes(
        fname_bytes[
            profile.fname.comparison_index_offset:
            comparison_end
        ],
        "little",
        signed=False,
    )
    number = int.from_bytes(
        fname_bytes[profile.fname.number_offset:number_end],
        "little",
        signed=False,
    )
    if comparison_index == 0 or comparison_index > 0x7FFFFFFF:
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.FNAME_INDEX_INVALID,
        ))
    if number != 0:
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.FNAME_NUMBER_NONZERO,
        ))

    block_mask = (1 << profile.pool.block_offset_bits) - 1
    name_block = comparison_index >> profile.pool.block_offset_bits
    offset_units = comparison_index & block_mask
    alternate = (comparison_index >> 14, comparison_index & ((1 << 14) - 1))
    if (name_block, offset_units) == alternate:
        raise _VerifierStopped(ComboVerifierResult(
            ComboVerifierStatus.REFUSED,
            ComboClassRelation.UNAVAILABLE,
            ComboOwnershipRelation.UNAVAILABLE,
            ComboGeometryState.NON_DISCRIMINATING,
            ComboSampleStability.NOT_OBSERVED,
            None,
            ComboVerifierReason.GEOMETRY_NON_DISCRIMINATING,
        ))

    pool = _checked_add(module_base, profile.pool.gnames_rva)
    allocator = _read_exact(
        reader,
        _checked_add(pool, profile.pool.current_block_offset),
        8,
    )
    current_block = int.from_bytes(allocator[:4], "little", signed=False)
    current_cursor = int.from_bytes(allocator[4:8], "little", signed=False)
    if (
        current_block > _MAX_BLOCK
        or not profile.entry.stride <= current_cursor <= _MAX_BLOCK_BYTES
        or current_cursor % profile.entry.stride
        or name_block > current_block
    ):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ALLOCATOR_STATE_INVALID,
        ))

    blocks_base = _checked_add(pool, profile.pool.blocks_offset)
    current_slot = _checked_add(
        blocks_base, _checked_multiply(current_block, _POINTER_SIZE)
    )
    block_slots = _read_exact(reader, current_slot, 16)
    current_block_pointer = int.from_bytes(block_slots[:8], "little", signed=False)
    next_block_pointer = int.from_bytes(block_slots[8:], "little", signed=False)
    if not _valid_pointer(current_block_pointer):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.UNAVAILABLE,
            ComboVerifierReason.BLOCK_POINTER_INVALID,
        ))
    if next_block_pointer != 0:
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.BLOCK_SENTINEL_INVALID,
        ))
    if name_block == current_block:
        name_block_pointer = current_block_pointer
    else:
        name_slot = _checked_add(
            blocks_base, _checked_multiply(name_block, _POINTER_SIZE)
        )
        name_block_pointer = int.from_bytes(
            _read_exact(reader, name_slot, _POINTER_SIZE),
            "little",
            signed=False,
        )
        if not _valid_pointer(name_block_pointer):
            raise _VerifierStopped(_failure(
                ComboVerifierStatus.UNAVAILABLE,
                ComboVerifierReason.BLOCK_POINTER_INVALID,
            ))

    entry_offset = _checked_multiply(offset_units, profile.entry.stride)
    if (
        entry_offset >= _MAX_BLOCK_BYTES
        or entry_offset % profile.entry.stride
    ):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ENTRY_RANGE_INVALID,
        ))
    entry_address = _checked_add(
        name_block_pointer,
        _checked_add_small(entry_offset, profile.entry.header_offset),
    )
    header_bytes = _read_exact(reader, entry_address, 2)
    entry_header = int.from_bytes(header_bytes, "little", signed=False)
    if entry_header & profile.entry.wide_mask:
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ENTRY_WIDE,
        ))
    length = (entry_header >> profile.entry.length_shift) & profile.entry.length_mask
    expected_bytes = profile.expected_class_name.encode("ascii")
    if not 1 <= length <= _MAX_NAME_LENGTH:
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ENTRY_HEADER_INVALID,
        ))
    if length != len(expected_bytes):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ENTRY_LENGTH_DIFFERENT,
        ))
    payload_relative = _checked_add_small(
        _checked_add_small(
            entry_offset,
            _checked_add_small(profile.entry.header_offset, 2),
        ),
        profile.entry.payload_gap,
    )
    entry_finish = _checked_add_small(payload_relative, length)
    if (
        entry_finish > _MAX_BLOCK_BYTES
        or (name_block == current_block and entry_finish > current_cursor)
    ):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ENTRY_RANGE_INVALID,
        ))
    payload = _read_exact(
        reader,
        _checked_add(
            entry_address,
            _checked_add_small(2, profile.entry.payload_gap),
        ),
        length,
    )
    if not _IDENTIFIER_PATTERN.fullmatch(payload):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.PAYLOAD_INVALID,
        ))
    class_name = payload.decode("ascii")
    class_relation = (
        ComboClassRelation.EXPECTED
        if class_name == profile.expected_class_name
        else ComboClassRelation.DIFFERENT
    )
    return _MemberComboProof(
        component,
        component_header[8:16],
        class_pointer,
        immediate_outer,
        comparison_index,
        number,
        current_block,
        current_cursor,
        current_block_pointer,
        name_block_pointer,
        entry_header,
        class_name,
        class_relation,
        ownership,
    )


def _read_pointer(reader: _BudgetedReader, address: int) -> int:
    value = int.from_bytes(_read_exact(reader, address, _POINTER_SIZE), "little")
    if not _valid_pointer(value):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.UNAVAILABLE,
            ComboVerifierReason.POINTER_UNAVAILABLE,
        ))
    return value


def _read_exact(reader: _BudgetedReader, address: int, length: int) -> bytes:
    result = reader.read(address, length)
    if result.state is MemoryReadState.SUCCESS and len(result.data) == length:
        return result.data
    if result.reason is MemoryReadReason.PARTIAL_READ or (
        result.state is MemoryReadState.SUCCESS and len(result.data) != length
    ):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.UNAVAILABLE,
            ComboVerifierReason.READ_INCOMPLETE,
        ))
    if result.state is MemoryReadState.REFUSED:
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.READ_REFUSED,
        ))
    raise _VerifierStopped(_failure(
        ComboVerifierStatus.ERROR,
        ComboVerifierReason.BACKEND_FAILURE,
    ))


def _checked_add(base: int, offset: int) -> int:
    if (
        not _valid_address(base)
        or isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset < 0
        or base > MAX_ADDRESS - offset
        or not _valid_address(base + offset)
    ):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ARITHMETIC_INVALID,
        ))
    return base + offset


def _valid_address(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and _MIN_ADDRESS <= value <= _MAX_ADDRESS
    )


def _checked_add_small(first: int, second: int) -> int:
    if (
        isinstance(first, bool)
        or isinstance(second, bool)
        or not isinstance(first, int)
        or not isinstance(second, int)
        or first < 0
        or second < 0
        or first > MAX_ADDRESS - second
    ):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ARITHMETIC_INVALID,
        ))
    return first + second


def _checked_multiply(first: int, second: int) -> int:
    if (
        isinstance(first, bool)
        or isinstance(second, bool)
        or not isinstance(first, int)
        or not isinstance(second, int)
        or first < 0
        or second < 0
        or (second != 0 and first > MAX_ADDRESS // second)
    ):
        raise _VerifierStopped(_failure(
            ComboVerifierStatus.REFUSED,
            ComboVerifierReason.ARITHMETIC_INVALID,
        ))
    return first * second


def _from_active_failure(state: ActiveSlotObservationState) -> ComboVerifierResult:
    if state is ActiveSlotObservationState.UNAVAILABLE:
        return _failure(
            ComboVerifierStatus.UNAVAILABLE,
            ComboVerifierReason.ACTIVE_EVIDENCE_UNAVAILABLE,
        )
    if state is ActiveSlotObservationState.ERROR:
        return _failure(
            ComboVerifierStatus.ERROR,
            ComboVerifierReason.BACKEND_FAILURE,
        )
    return _failure(
        ComboVerifierStatus.REFUSED,
        ComboVerifierReason.ACTIVE_EVIDENCE_UNAVAILABLE,
    )


def _failure(
    status: ComboVerifierStatus,
    reason: ComboVerifierReason,
) -> ComboVerifierResult:
    return ComboVerifierResult(
        status,
        ComboClassRelation.UNAVAILABLE,
        ComboOwnershipRelation.UNAVAILABLE,
        ComboGeometryState.UNAVAILABLE,
        ComboSampleStability.NOT_OBSERVED,
        None,
        reason,
    )


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ComboVerifierProfileFormatError(
                ComboProfileErrorReason.DUPLICATE_FIELD
            )
        result[key] = value
    return result


def _require_exact_fields(raw: Mapping[str, object], required: set[str]) -> None:
    if any(not isinstance(name, str) or name not in required for name in raw):
        raise ComboVerifierProfileFormatError(ComboProfileErrorReason.UNKNOWN_FIELD)
    if required.difference(raw):
        raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MISSING_FIELD)


def _nested(value: object, fields: set[str]) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MALFORMED)
    _require_exact_fields(value, fields)
    return value


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MALFORMED)
    return value


def _integer_range(value: object, minimum: int, maximum: int) -> int:
    parsed = _integer(value)
    if not minimum <= parsed <= maximum:
        raise ComboVerifierProfileFormatError(ComboProfileErrorReason.RANGE_INVALID)
    return parsed


def _hex_range(value: object, minimum: int, maximum: int) -> int:
    if not isinstance(value, str) or not _HEX_PATTERN.fullmatch(value):
        raise ComboVerifierProfileFormatError(ComboProfileErrorReason.MALFORMED)
    parsed = int(value, 16)
    if not minimum <= parsed <= maximum:
        raise ComboVerifierProfileFormatError(ComboProfileErrorReason.RANGE_INVALID)
    return parsed
