"""One-shot verification of the validated production read path.

This operation accepts no address input and never exposes the trusted module
base or returned bytes. It performs one exact two-byte read only when an exact
build-validation session is still accepted and open.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from dragonsword_accessibility.memory.build_validation import BuildValidationSession
from dragonsword_accessibility.memory.reader import (
    MAX_ADDRESS,
    MemoryReader,
    MemoryReadState,
    ValidatedProcessMemoryReader,
)
from dragonsword_accessibility.models import ReadPathVerificationState


class ReadPathVerificationReason(str, Enum):
    NOT_REQUESTED = "Explicit read-path verification was not requested"
    PROFILE_REQUIRED = "A build profile is required"
    PE_SIGNATURE_MATCH = "Validated module begins with the PE signature"
    BUILD_NOT_VALIDATED = "Exact build validation was not accepted"
    MODULE_BASE_UNAVAILABLE = "Validated module base is unavailable"
    HANDLE_UNAVAILABLE = "Validated process handle is unavailable"
    SIGNATURE_MISMATCH = "Validated module does not begin with the PE signature"
    READ_REFUSED = "The bounded reader refused the verification read"
    READ_FAILURE = "The bounded reader could not complete the verification read"
    UNEXPECTED_FAILURE = "Unexpected read-path verification failure"


@dataclass(frozen=True)
class ReadPathVerificationResult:
    state: ReadPathVerificationState
    reason: ReadPathVerificationReason
    detail: str

    @property
    def verified(self) -> bool:
        return self.state is ReadPathVerificationState.VERIFIED

    @classmethod
    def not_requested(cls) -> "ReadPathVerificationResult":
        return cls(
            ReadPathVerificationState.NOT_REQUESTED,
            ReadPathVerificationReason.NOT_REQUESTED,
            "No process-memory read was attempted.",
        )

    @classmethod
    def profile_required(cls) -> "ReadPathVerificationResult":
        return _refusal(
            ReadPathVerificationReason.PROFILE_REQUIRED,
            "Use --verify-read-path only together with --build-profile.",
        )


ReaderFactory = Callable[[BuildValidationSession], MemoryReader]


def verify_read_path(
    session: BuildValidationSession,
    reader_factory: ReaderFactory = ValidatedProcessMemoryReader,
) -> ReadPathVerificationResult:
    """Perform at most one exact two-byte read at the trusted module base."""

    if not session.result.accepted:
        return _refusal(
            ReadPathVerificationReason.BUILD_NOT_VALIDATED,
            "Exact executable validation must succeed before the read path is used.",
        )
    identity = session.result.identity
    module_base = None if identity is None else identity.module_base
    if not _valid_module_base(module_base):
        return _refusal(
            ReadPathVerificationReason.MODULE_BASE_UNAVAILABLE,
            "The accepted runtime identity has no trusted module base.",
        )
    if session.process is None or session.process.closed:
        return _refusal(
            ReadPathVerificationReason.HANDLE_UNAVAILABLE,
            "The accepted session no longer owns an open process handle.",
        )

    try:
        read_result = reader_factory(session).read(module_base, 2)
    except Exception:
        return _error(
            ReadPathVerificationReason.UNEXPECTED_FAILURE,
            "Verification failed unexpectedly; no result bytes were retained.",
        )

    if read_result.state is MemoryReadState.REFUSED:
        return _refusal(
            ReadPathVerificationReason.READ_REFUSED,
            "The bounded reader refused the single verification read.",
        )
    if read_result.state is not MemoryReadState.SUCCESS:
        return _error(
            ReadPathVerificationReason.READ_FAILURE,
            "The single verification read did not complete exactly.",
        )
    if read_result.data != b"MZ":
        return _refusal(
            ReadPathVerificationReason.SIGNATURE_MISMATCH,
            "The single read did not match the required PE signature.",
        )
    return ReadPathVerificationResult(
        ReadPathVerificationState.VERIFIED,
        ReadPathVerificationReason.PE_SIGNATURE_MATCH,
        "One exact two-byte PE signature read verified the production read path.",
    )


def _valid_module_base(module_base: object) -> bool:
    return (
        isinstance(module_base, int)
        and not isinstance(module_base, bool)
        and 0 < module_base <= MAX_ADDRESS
    )


def _refusal(
    reason: ReadPathVerificationReason,
    detail: str,
) -> ReadPathVerificationResult:
    return ReadPathVerificationResult(
        ReadPathVerificationState.REFUSED,
        reason,
        detail,
    )


def _error(
    reason: ReadPathVerificationReason,
    detail: str,
) -> ReadPathVerificationResult:
    return ReadPathVerificationResult(ReadPathVerificationState.ERROR, reason, detail)
