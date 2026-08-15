"""Typed, bounded, read-only memory-reader foundation.

No game-specific address is approved here. A reader borrows the process handle
owned by an accepted build-validation session and never closes or exposes it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from dragonsword_accessibility.memory.build_validation import BuildValidationSession


MAX_ADDRESS = (1 << 64) - 1
MAX_READ_LENGTH = 64 * 1024


class MemoryReadState(str, Enum):
    SUCCESS = "Success"
    REFUSED = "Refused"
    ERROR = "Error"


class MemoryReadReason(str, Enum):
    EXACT_READ = "Exact read completed"
    BUILD_NOT_VALIDATED = "Exact build is not validated"
    HANDLE_UNAVAILABLE = "Validated process handle is unavailable"
    NULL_ADDRESS = "Null address is not readable"
    INVALID_ADDRESS = "Address must be a positive unsigned 64-bit integer"
    INVALID_LENGTH = "Read length must be a positive integer"
    READ_TOO_LARGE = "Read length exceeds the safety limit"
    RANGE_OVERFLOW = "Read range exceeds the unsigned 64-bit address space"
    BACKEND_FAILURE = "ReadProcessMemory failed"
    PARTIAL_READ = "ReadProcessMemory returned fewer bytes than requested"


@dataclass(frozen=True)
class MemoryReadResult:
    """One exact read result with no native exception or handle exposure."""

    state: MemoryReadState
    reason: MemoryReadReason
    detail: str
    data: bytes = b""

    @property
    def succeeded(self) -> bool:
        return self.state is MemoryReadState.SUCCESS


class MemoryReader(Protocol):
    """Injected contract for one bounded, exact-length read."""

    def read(self, address: int, length: int) -> MemoryReadResult: ...


class ValidatedProcessMemoryReader:
    """Borrow a handle only while its exact-build session remains accepted.

    The session owns the process handle. Closing the session closes that handle;
    this reader has no independent close operation and refuses subsequent reads.
    """

    def __init__(self, session: BuildValidationSession) -> None:
        self._session = session

    def read(self, address: int, length: int) -> MemoryReadResult:
        if not self._session.result.accepted:
            return _refusal(
                MemoryReadReason.BUILD_NOT_VALIDATED,
                "A successful exact-build validation is required before reading.",
            )
        process = self._session.process
        if process is None or process.closed:
            return _refusal(
                MemoryReadReason.HANDLE_UNAVAILABLE,
                "The validated session no longer owns an open process handle.",
            )

        invalid = _validate_range(address, length)
        if invalid is not None:
            return invalid

        try:
            data = process._read_memory(address, length)
        except Exception:
            return _error(
                MemoryReadReason.BACKEND_FAILURE,
                "The read-only backend failed; no bytes were accepted.",
            )
        if not isinstance(data, bytes):
            return _error(
                MemoryReadReason.BACKEND_FAILURE,
                "The read-only backend returned an invalid payload.",
            )
        if len(data) != length:
            return _error(
                MemoryReadReason.PARTIAL_READ,
                f"Requested {length} bytes but received {len(data)}.",
            )
        return MemoryReadResult(
            state=MemoryReadState.SUCCESS,
            reason=MemoryReadReason.EXACT_READ,
            detail=f"Read exactly {length} bytes.",
            data=data,
        )


def _validate_range(address: int, length: int) -> MemoryReadResult | None:
    if isinstance(address, bool) or not isinstance(address, int):
        return _refusal(
            MemoryReadReason.INVALID_ADDRESS,
            "Address must be an integer in the unsigned 64-bit address space.",
        )
    if address == 0:
        return _refusal(MemoryReadReason.NULL_ADDRESS, "Address zero was refused.")
    if address < 0 or address > MAX_ADDRESS:
        return _refusal(
            MemoryReadReason.INVALID_ADDRESS,
            "Address is outside the unsigned 64-bit address space.",
        )
    if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
        return _refusal(
            MemoryReadReason.INVALID_LENGTH,
            "Read length must be a positive integer.",
        )
    if length > MAX_READ_LENGTH:
        return _refusal(
            MemoryReadReason.READ_TOO_LARGE,
            f"Read length exceeds the {MAX_READ_LENGTH}-byte safety limit.",
        )
    if address > MAX_ADDRESS - (length - 1):
        return _refusal(
            MemoryReadReason.RANGE_OVERFLOW,
            "Address plus read length exceeds the unsigned 64-bit range.",
        )
    return None


def _refusal(reason: MemoryReadReason, detail: str) -> MemoryReadResult:
    return MemoryReadResult(MemoryReadState.REFUSED, reason, detail)


def _error(reason: MemoryReadReason, detail: str) -> MemoryReadResult:
    return MemoryReadResult(MemoryReadState.ERROR, reason, detail)
