"""One-shot, fail-closed observation of the active DragonSword party slot.

Only the world-to-controller chain and the minimum party identity fields are
read. The transaction never observes combat state and never exposes addresses,
pointer values, handles, or raw bytes in its typed result.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
import re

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
    ActiveSlotObservationResult,
    ActiveSlotObservationState,
)


_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_HEX_PATTERN = re.compile(r"^0x[0-9a-fA-F]+$")
_MAX_RVA = (1 << 32) - 1
_MAX_FIELD_OFFSET = 0xFFFF
_MIN_LOCAL_PLAYERS = 1
# DragonSword is single-player, while four is a conservative UE local-player
# ceiling that still keeps LocalPlayers[0] traversal tightly bounded.
_MAX_LOCAL_PLAYERS = 4
_POINTER_SIZE = 8
_MIN_POINTER = 0x10000
_MAX_POINTER = 0x00007FFFFFFFFFFF

_OFFSET_NAMES = (
    "world_owning_game_instance",
    "game_instance_local_players",
    "local_player_player_controller",
    "controller_pawn",
    "controller_acknowledged_pawn",
    "controller_current_pc_index",
    "controller_first_pc",
    "controller_second_pc",
    "controller_third_pc",
)


class ObservationProfileFormatError(ValueError):
    """Raised when build-specific observation metadata is not trustworthy."""


@dataclass(frozen=True)
class ActiveSlotOffsets:
    world_owning_game_instance: int
    game_instance_local_players: int
    local_player_player_controller: int
    controller_pawn: int
    controller_acknowledged_pawn: int
    controller_current_pc_index: int
    controller_first_pc: int
    controller_second_pc: int
    controller_third_pc: int


@dataclass(frozen=True)
class ActiveSlotObservationProfile:
    """Strict build-bound metadata for the permitted observation only."""

    format_version: int
    build_executable_sha256: str
    gworld_rva: int
    current_pc_index_base: int
    offsets: ActiveSlotOffsets

    @classmethod
    def load(cls, path: Path) -> "ActiveSlotObservationProfile":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ObservationProfileFormatError(
                f"Could not read observation profile: {exc}"
            ) from exc
        if not isinstance(raw, dict):
            raise ObservationProfileFormatError(
                "Observation profile root must be an object."
            )
        return cls.parse(raw)

    @classmethod
    def parse(cls, raw: Mapping[str, object]) -> "ActiveSlotObservationProfile":
        required = {
            "format_version",
            "build_executable_sha256",
            "gworld_rva",
            "current_pc_index_base",
            "offsets",
        }
        _require_exact_fields(raw, required, "Observation profile")
        if (
            isinstance(raw["format_version"], bool)
            or not isinstance(raw["format_version"], int)
            or raw["format_version"] != 1
        ):
            raise ObservationProfileFormatError(
                "Unsupported observation profile format version."
            )
        digest = raw["build_executable_sha256"]
        if not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(
            digest.lower()
        ):
            raise ObservationProfileFormatError(
                "Observation profile build_executable_sha256 must be a "
                "64-character hex digest."
            )
        gworld_rva = _parse_hex_value(raw["gworld_rva"], "gworld_rva", _MAX_RVA)
        index_base = raw["current_pc_index_base"]
        if (
            isinstance(index_base, bool)
            or not isinstance(index_base, int)
            or index_base not in (0, 1)
        ):
            raise ObservationProfileFormatError(
                "Observation profile current_pc_index_base must be 0 or 1."
            )
        offsets_raw = raw["offsets"]
        if not isinstance(offsets_raw, dict):
            raise ObservationProfileFormatError(
                "Observation profile offsets must be an object."
            )
        _require_exact_fields(offsets_raw, set(_OFFSET_NAMES), "Observation offsets")
        parsed_offsets = {
            name: _parse_hex_value(offsets_raw[name], name, _MAX_FIELD_OFFSET)
            for name in _OFFSET_NAMES
        }
        controller_offsets = (
            parsed_offsets["controller_pawn"],
            parsed_offsets["controller_acknowledged_pawn"],
            parsed_offsets["controller_current_pc_index"],
            parsed_offsets["controller_first_pc"],
            parsed_offsets["controller_second_pc"],
            parsed_offsets["controller_third_pc"],
        )
        if len(set(controller_offsets)) != len(controller_offsets):
            raise ObservationProfileFormatError(
                "Observation profile controller offsets must be distinct."
            )
        return cls(
            format_version=1,
            build_executable_sha256=digest.lower(),
            gworld_rva=gworld_rva,
            current_pc_index_base=index_base,
            offsets=ActiveSlotOffsets(**parsed_offsets),
        )


@dataclass(frozen=True)
class _RawObservation:
    world: int
    game_instance: int
    local_players_data: int
    local_players_count: int
    local_player: int
    controller: int
    current_pc_index: int
    pawn: int
    acknowledged_pawn: int
    party: tuple[int, int, int]


@dataclass(frozen=True)
class _ResolvedActivePartySample:
    """Private pointer-bearing result retained inside the observation boundary."""

    raw: _RawObservation
    active_slot: int
    active_party_member: int


class _ActiveSlotFailureKind(str, Enum):
    SEMANTIC_UNAVAILABLE = "SEMANTIC_UNAVAILABLE"
    PARTIAL_READ = "PARTIAL_READ"
    POINTER_OR_COMPONENT_UNAVAILABLE = "POINTER_OR_COMPONENT_UNAVAILABLE"
    PREREQUISITE_REFUSED = "PREREQUISITE_REFUSED"
    READER_REFUSED = "READER_REFUSED"
    BUILD_OR_PROFILE_REFUSED = "BUILD_OR_PROFILE_REFUSED"
    BACKEND_ERROR = "BACKEND_ERROR"


@dataclass(frozen=True)
class _ActiveSlotPrerequisiteFailure:
    result: ActiveSlotObservationResult
    kind: _ActiveSlotFailureKind


class _ObservationStopped(RuntimeError):
    def __init__(
        self,
        result: ActiveSlotObservationResult,
        kind: _ActiveSlotFailureKind = _ActiveSlotFailureKind.SEMANTIC_UNAVAILABLE,
    ) -> None:
        super().__init__(result.reason)
        self.result = result
        self.kind = kind


ReaderFactory = Callable[[BuildValidationSession], MemoryReader]


def observe_active_slot(
    session: BuildValidationSession,
    read_path_verification: ReadPathVerificationResult,
    profile: ActiveSlotObservationProfile,
    reader_factory: ReaderFactory = ValidatedProcessMemoryReader,
) -> ActiveSlotObservationResult:
    """Perform exactly one bounded, double-sampled observation transaction."""

    failure = _active_slot_prerequisite_failure(
        session, read_path_verification, profile
    )
    if failure is not None:
        return failure
    identity = session.result.identity
    assert identity is not None and identity.module_base is not None
    module_base = identity.module_base

    try:
        reader = reader_factory(session)
        first = _read_raw_observation(reader, module_base, profile)
        second = _read_raw_observation(reader, module_base, profile)
    except _ObservationStopped as stopped:
        return stopped.result
    except Exception:
        return _error("The observation transaction failed unexpectedly.")

    if first != second:
        return _unavailable(
            "The party observation changed during the bounded transaction."
        )
    return _resolve(first, profile.current_pc_index_base)


def _active_slot_prerequisite_failure(
    session: BuildValidationSession,
    read_path_verification: ReadPathVerificationResult,
    profile: ActiveSlotObservationProfile,
) -> ActiveSlotObservationResult | None:
    """Return the existing 3C refusal before any observation reader is used."""

    failure = _active_slot_prerequisite_failure_detail(
        session, read_path_verification, profile
    )
    return None if failure is None else failure.result


def _active_slot_prerequisite_failure_detail(
    session: BuildValidationSession,
    read_path_verification: ReadPathVerificationResult,
    profile: ActiveSlotObservationProfile,
) -> _ActiveSlotPrerequisiteFailure | None:
    """Return a private typed 3C failure without changing its public result."""

    if not session.result.accepted:
        return _ActiveSlotPrerequisiteFailure(
            _refused("Exact executable validation must succeed before observation."),
            _ActiveSlotFailureKind.BUILD_OR_PROFILE_REFUSED,
        )
    if not read_path_verification.verified:
        return _ActiveSlotPrerequisiteFailure(
            _refused("The production read path must be verified before observation."),
            _ActiveSlotFailureKind.PREREQUISITE_REFUSED,
        )
    if session.process is None or session.process.closed:
        return _ActiveSlotPrerequisiteFailure(
            _refused(
                "The validated session no longer owns an open read-only process handle."
            ),
            _ActiveSlotFailureKind.PREREQUISITE_REFUSED,
        )
    if (
        session.result.executable_sha256 is None
        or session.result.executable_sha256 != profile.build_executable_sha256
    ):
        return _ActiveSlotPrerequisiteFailure(
            _refused(
                "The observation profile is not bound to the validated executable build."
            ),
            _ActiveSlotFailureKind.BUILD_OR_PROFILE_REFUSED,
        )
    identity = session.result.identity
    module_base = None if identity is None else identity.module_base
    if not _valid_pointer(module_base):
        return _ActiveSlotPrerequisiteFailure(
            _refused("The validated runtime identity has no usable main-module base."),
            _ActiveSlotFailureKind.BUILD_OR_PROFILE_REFUSED,
        )
    return None


def _read_resolved_active_party_sample(
    reader: MemoryReader,
    module_base: int,
    profile: ActiveSlotObservationProfile,
) -> _ResolvedActivePartySample:
    """Apply every 3C active-slot invariant to one complete private sample."""

    raw = _read_raw_observation(reader, module_base, profile)
    resolved = _resolve(raw, profile.current_pc_index_base)
    if (
        resolved.status is not ActiveSlotObservationState.CONFIRMED
        or resolved.active_slot is None
    ):
        raise _ObservationStopped(
            resolved, _ActiveSlotFailureKind.SEMANTIC_UNAVAILABLE
        )
    return _ResolvedActivePartySample(
        raw=raw,
        active_slot=resolved.active_slot,
        active_party_member=raw.party[resolved.active_slot - 1],
    )


def _read_raw_observation(
    reader: MemoryReader,
    module_base: int,
    profile: ActiveSlotObservationProfile,
) -> _RawObservation:
    offsets = profile.offsets
    world = _read_pointer(reader, _checked_add(module_base, profile.gworld_rva))
    game_instance = _read_pointer(
        reader, _checked_add(world, offsets.world_owning_game_instance)
    )
    local_players = _read_exact(
        reader,
        _checked_add(game_instance, offsets.game_instance_local_players),
        12,
    )
    local_players_data = int.from_bytes(local_players[:8], "little", signed=False)
    local_players_count = int.from_bytes(local_players[8:12], "little", signed=True)
    if not _valid_pointer(local_players_data):
        raise _ObservationStopped(
            _unavailable("LocalPlayers data is unavailable."),
            _ActiveSlotFailureKind.POINTER_OR_COMPONENT_UNAVAILABLE,
        )
    if not _MIN_LOCAL_PLAYERS <= local_players_count <= _MAX_LOCAL_PLAYERS:
        raise _ObservationStopped(
            _unavailable(
                "LocalPlayers count is outside the accepted single-player safety range."
            ),
            _ActiveSlotFailureKind.SEMANTIC_UNAVAILABLE,
        )
    local_player = _read_pointer(reader, local_players_data)
    controller = _read_pointer(
        reader, _checked_add(local_player, offsets.local_player_player_controller)
    )
    current_pc_index = _read_exact(
        reader,
        _checked_add(controller, offsets.controller_current_pc_index),
        1,
    )[0]
    pawn = _read_pointer(reader, _checked_add(controller, offsets.controller_pawn))
    acknowledged_pawn = _read_pointer(
        reader, _checked_add(controller, offsets.controller_acknowledged_pawn)
    )
    party = (
        _read_pointer(reader, _checked_add(controller, offsets.controller_first_pc)),
        _read_pointer(reader, _checked_add(controller, offsets.controller_second_pc)),
        _read_pointer(reader, _checked_add(controller, offsets.controller_third_pc)),
    )
    return _RawObservation(
        world=world,
        game_instance=game_instance,
        local_players_data=local_players_data,
        local_players_count=local_players_count,
        local_player=local_player,
        controller=controller,
        current_pc_index=current_pc_index,
        pawn=pawn,
        acknowledged_pawn=acknowledged_pawn,
        party=party,
    )


def _resolve(
    observation: _RawObservation,
    current_pc_index_base: int,
) -> ActiveSlotObservationResult:
    party = observation.party
    if len(set(party)) != 3:
        return _unavailable("Party members are not three distinct objects.")
    matches = [index + 1 for index, member in enumerate(party) if member == observation.pawn]
    acknowledged_matches = [
        index + 1
        for index, member in enumerate(party)
        if member == observation.acknowledged_pawn
    ]
    if len(matches) != 1 or len(acknowledged_matches) != 1:
        return _unavailable(
            "Pawn and acknowledged pawn do not each identify a unique party member."
        )
    if matches[0] != acknowledged_matches[0]:
        return _unavailable(
            "Pawn and acknowledged pawn identify different party members."
        )
    slot = matches[0]
    minimum = current_pc_index_base
    maximum = current_pc_index_base + 2
    if not minimum <= observation.current_pc_index <= maximum:
        return _unavailable(
            "CurrentPCIndex is outside the profile-declared three-slot range."
        )
    indexed_slot = observation.current_pc_index - current_pc_index_base + 1
    if indexed_slot != slot:
        return _unavailable(
            "CurrentPCIndex contradicts the independently resolved party slot."
        )
    index_semantics = "zero-based" if current_pc_index_base == 0 else "one-based"
    return ActiveSlotObservationResult(
        status=ActiveSlotObservationState.CONFIRMED,
        active_slot=slot,
        evidence=(
            "Pawn, acknowledged pawn, and the profile-declared "
            f"{index_semantics} party index agree on one unique party member."
        ),
        reason="The two bounded samples were identical.",
    )


def _read_pointer(reader: MemoryReader, address: int) -> int:
    value = int.from_bytes(_read_exact(reader, address, _POINTER_SIZE), "little")
    if not _valid_pointer(value):
        raise _ObservationStopped(
            _unavailable("A required pointer in the observation chain is unavailable."),
            _ActiveSlotFailureKind.POINTER_OR_COMPONENT_UNAVAILABLE,
        )
    return value


def _read_exact(reader: MemoryReader, address: int, length: int) -> bytes:
    result = reader.read(address, length)
    if result.state is MemoryReadState.SUCCESS:
        return result.data
    if result.reason is MemoryReadReason.PARTIAL_READ:
        raise _ObservationStopped(
            _unavailable("A required observation read was incomplete."),
            _ActiveSlotFailureKind.PARTIAL_READ,
        )
    if result.state is MemoryReadState.REFUSED:
        raise _ObservationStopped(
            _refused("The bounded reader refused a required observation read."),
            _ActiveSlotFailureKind.READER_REFUSED,
        )
    raise _ObservationStopped(
        _error("The read-only backend could not complete the observation transaction."),
        _ActiveSlotFailureKind.BACKEND_ERROR,
    )


def _checked_add(base: int, offset: int) -> int:
    if (
        not _valid_pointer(base)
        or isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset <= 0
        or base > MAX_ADDRESS - offset
        or base + offset > _MAX_POINTER
    ):
        raise _ObservationStopped(
            _unavailable("A required observation address could not be derived safely."),
            _ActiveSlotFailureKind.POINTER_OR_COMPONENT_UNAVAILABLE,
        )
    return base + offset


def _valid_pointer(value: object) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and _MIN_POINTER <= value <= _MAX_POINTER
        and value % _POINTER_SIZE == 0
    )


def _parse_hex_value(value: object, name: str, maximum: int) -> int:
    if not isinstance(value, str) or not _HEX_PATTERN.fullmatch(value):
        raise ObservationProfileFormatError(
            f"Observation profile {name} must be hexadecimal text beginning with 0x."
        )
    parsed = int(value, 16)
    if parsed <= 0 or parsed > maximum:
        raise ObservationProfileFormatError(
            f"Observation profile {name} is outside its accepted range."
        )
    return parsed


def _require_exact_fields(
    raw: Mapping[str, object], required: set[str], label: str
) -> None:
    unknown = sorted(str(name) for name in raw if name not in required)
    if unknown:
        raise ObservationProfileFormatError(
            f"{label} contains unknown fields: {', '.join(unknown)}."
        )
    missing = sorted(required.difference(raw))
    if missing:
        raise ObservationProfileFormatError(
            f"{label} is missing required fields: {', '.join(missing)}."
        )


def _unavailable(reason: str) -> ActiveSlotObservationResult:
    return ActiveSlotObservationResult(
        ActiveSlotObservationState.UNAVAILABLE,
        None,
        "The bounded party identity checks did not produce stable agreement.",
        reason,
    )


def _refused(reason: str) -> ActiveSlotObservationResult:
    return ActiveSlotObservationResult(
        ActiveSlotObservationState.REFUSED,
        None,
        "No active party slot was accepted.",
        reason,
    )


def _error(reason: str) -> ActiveSlotObservationResult:
    return ActiveSlotObservationResult(
        ActiveSlotObservationState.ERROR,
        None,
        "No active party slot was accepted.",
        reason,
    )
