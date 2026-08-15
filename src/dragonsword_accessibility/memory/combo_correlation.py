"""Metadata-only categorical matching for stable combo-candidate pairs.

This module performs no process access. It accepts only a sanitized result from
one existing observation scope and discards any stable pair at its public result
boundary.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
import re

from dragonsword_accessibility.models import (
    ComboCorrelationReason,
    ComboCorrelationResult,
    ComboCorrelationScope,
    ComboCorrelationStatus,
    ComboSampleStability,
    ComboSignalCandidateReason,
    ComboSignalCandidateResult,
    ComboSignalCandidateStatus,
    InactiveComboSignalCandidateReason,
    InactiveComboSignalCandidateResult,
    InactiveComboSignalCandidateStatus,
)


_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_MIN_CANDIDATE = -128
_MAX_CANDIDATE = 127


class ComboCorrelationProfileErrorReason(str, Enum):
    UNAVAILABLE = "Profile unavailable"
    MALFORMED = "Malformed JSON or value"
    UNKNOWN_FIELD = "Unknown field"
    MISSING_FIELD = "Missing field"
    DUPLICATE_FIELD = "Duplicate field"
    DUPLICATE_PAIR = "Duplicate pair"
    UNSUPPORTED_VERSION = "Unsupported version"
    RANGE_INVALID = "Value outside accepted range"


class ComboCorrelationProfileFormatError(ValueError):
    """Strict correlation-profile rejection with a fixed reason category."""

    def __init__(self, reason: ComboCorrelationProfileErrorReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class ComboCorrelationProfile:
    """Exact-build historical pair catalog for the two observation scopes."""

    format_version: int
    executable_sha256: str
    active_component_pairs: frozenset[tuple[int, int]]
    selected_inactive_pairs: frozenset[tuple[int, int]]

    @classmethod
    def load(cls, path: Path) -> "ComboCorrelationProfile":
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.UNAVAILABLE
            ) from exc
        try:
            raw = json.loads(text, object_pairs_hook=_strict_object)
        except ComboCorrelationProfileFormatError:
            raise
        except (json.JSONDecodeError, UnicodeError, ValueError, TypeError) as exc:
            raise ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.MALFORMED
            ) from exc
        if not isinstance(raw, dict):
            raise ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.MALFORMED
            )
        return cls.parse(raw)

    @classmethod
    def parse(cls, raw: Mapping[str, object]) -> "ComboCorrelationProfile":
        required = {
            "format_version",
            "executable_sha256",
            "active_component_pairs",
            "selected_inactive_pairs",
        }
        _require_exact_fields(raw, required)
        version = _integer(raw["format_version"])
        if version != 1:
            raise ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.UNSUPPORTED_VERSION
            )
        digest = raw["executable_sha256"]
        if not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(
            digest.lower()
        ):
            raise ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.MALFORMED
            )
        return cls(
            format_version=version,
            executable_sha256=digest.lower(),
            active_component_pairs=_pair_catalog(raw["active_component_pairs"]),
            selected_inactive_pairs=_pair_catalog(raw["selected_inactive_pairs"]),
        )


def match_combo_correlation(
    executable_sha256: str | None,
    profile: ComboCorrelationProfile,
    *,
    active_candidates: ComboSignalCandidateResult | None = None,
    inactive_candidates: InactiveComboSignalCandidateResult | None = None,
) -> ComboCorrelationResult:
    """Report only catalog membership for exactly one stable observation scope."""

    if active_candidates is not None and not isinstance(
        active_candidates, ComboSignalCandidateResult
    ):
        return ComboCorrelationResult.error()
    if inactive_candidates is not None and not isinstance(
        inactive_candidates, InactiveComboSignalCandidateResult
    ):
        return ComboCorrelationResult.error()
    if (
        not isinstance(executable_sha256, str)
        or not _SHA256_PATTERN.fullmatch(executable_sha256)
    ):
        return ComboCorrelationResult.refused(
            ComboCorrelationReason.BUILD_NOT_VALIDATED
        )
    if executable_sha256 != profile.executable_sha256:
        return ComboCorrelationResult.refused(
            ComboCorrelationReason.PROFILE_BUILD_MISMATCH
        )
    active_requested = (
        active_candidates is not None
        and active_candidates.status is not ComboSignalCandidateStatus.NOT_REQUESTED
    )
    inactive_requested = (
        inactive_candidates is not None
        and inactive_candidates.status
        is not InactiveComboSignalCandidateStatus.NOT_REQUESTED
    )
    if active_requested == inactive_requested:
        return ComboCorrelationResult.refused(
            ComboCorrelationReason.EXACTLY_ONE_SCOPE_REQUIRED
        )

    if active_requested:
        assert active_candidates is not None
        if active_candidates.status is ComboSignalCandidateStatus.ERROR:
            return ComboCorrelationResult.error()
        if active_candidates.status is ComboSignalCandidateStatus.REFUSED:
            return ComboCorrelationResult.refused(
                ComboCorrelationReason.OBSERVATION_REFUSED
            )
        if active_candidates.reason in (
            ComboSignalCandidateReason.AUTHORITATIVE_EVIDENCE_CHANGED,
            ComboSignalCandidateReason.CANDIDATES_CHANGED,
        ):
            return ComboCorrelationResult.changed(
                ComboCorrelationScope.ACTIVE_COMPONENT
            )
        if (
            active_candidates.status is not ComboSignalCandidateStatus.OBSERVED
            or active_candidates.reason
            is not ComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES
            or active_candidates.sample_stability is not ComboSampleStability.STABLE
        ):
            return ComboCorrelationResult.unavailable(
                ComboCorrelationScope.ACTIVE_COMPONENT
            )
        pair = _result_pair(
            active_candidates.candidate_a,
            active_candidates.candidate_b,
        )
        catalog = profile.active_component_pairs
        scope = ComboCorrelationScope.ACTIVE_COMPONENT
    else:
        assert inactive_candidates is not None
        if inactive_candidates.status is InactiveComboSignalCandidateStatus.ERROR:
            return ComboCorrelationResult.error()
        if inactive_candidates.status is InactiveComboSignalCandidateStatus.REFUSED:
            return ComboCorrelationResult.refused(
                ComboCorrelationReason.OBSERVATION_REFUSED
            )
        if inactive_candidates.reason in (
            InactiveComboSignalCandidateReason.SELECTED_EVIDENCE_CHANGED,
            InactiveComboSignalCandidateReason.CANDIDATES_CHANGED,
        ):
            return ComboCorrelationResult.changed(
                ComboCorrelationScope.SELECTED_INACTIVE
            )
        if (
            inactive_candidates.status
            is not InactiveComboSignalCandidateStatus.OBSERVED
            or inactive_candidates.reason
            is not InactiveComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES
            or inactive_candidates.proof_stability is not ComboSampleStability.STABLE
        ):
            return ComboCorrelationResult.unavailable(
                ComboCorrelationScope.SELECTED_INACTIVE
            )
        pair = _result_pair(
            inactive_candidates.candidate_a,
            inactive_candidates.candidate_b,
        )
        catalog = profile.selected_inactive_pairs
        scope = ComboCorrelationScope.SELECTED_INACTIVE

    if pair is None:
        return ComboCorrelationResult.unavailable(scope)
    if pair in catalog:
        return ComboCorrelationResult(
            ComboCorrelationStatus.MATCHED,
            ComboCorrelationReason.STABLE_PAIR_IN_CATALOG,
            scope,
        )
    return ComboCorrelationResult(
        ComboCorrelationStatus.NOT_MATCHED,
        ComboCorrelationReason.STABLE_PAIR_NOT_IN_CATALOG,
        scope,
    )


def _pair_catalog(value: object) -> frozenset[tuple[int, int]]:
    if not isinstance(value, list) or not value:
        raise ComboCorrelationProfileFormatError(
            ComboCorrelationProfileErrorReason.MALFORMED
        )
    pairs: set[tuple[int, int]] = set()
    for entry in value:
        if not isinstance(entry, list) or len(entry) != 2:
            raise ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.MALFORMED
            )
        pair = (_candidate(entry[0]), _candidate(entry[1]))
        if pair in pairs:
            raise ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.DUPLICATE_PAIR
            )
        pairs.add(pair)
    return frozenset(pairs)


def _result_pair(first: object, second: object) -> tuple[int, int] | None:
    try:
        return (_candidate(first), _candidate(second))
    except ComboCorrelationProfileFormatError:
        return None


def _candidate(value: object) -> int:
    parsed = _integer(value)
    if not _MIN_CANDIDATE <= parsed <= _MAX_CANDIDATE:
        raise ComboCorrelationProfileFormatError(
            ComboCorrelationProfileErrorReason.RANGE_INVALID
        )
    return parsed


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ComboCorrelationProfileFormatError(
            ComboCorrelationProfileErrorReason.MALFORMED
        )
    return value


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.DUPLICATE_FIELD
            )
        result[key] = value
    return result


def _require_exact_fields(raw: Mapping[str, object], required: set[str]) -> None:
    if any(not isinstance(name, str) or name not in required for name in raw):
        raise ComboCorrelationProfileFormatError(
            ComboCorrelationProfileErrorReason.UNKNOWN_FIELD
        )
    if required.difference(raw):
        raise ComboCorrelationProfileFormatError(
            ComboCorrelationProfileErrorReason.MISSING_FIELD
        )
