"""Offline-testable exact-build identity and refusal contracts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
from pathlib import Path
import re
from typing import Mapping, Protocol

from dragonsword_accessibility.memory.process import (
    OwnedReadOnlyProcess,
    ProcessAccessError,
    ReadOnlyHandleBackend,
)
from dragonsword_accessibility.models import BuildValidationState


_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_MAX_UINT64 = (1 << 64) - 1


class ProfileFormatError(ValueError):
    """Raised when a build profile cannot be trusted."""


class ProcessNotFoundError(LookupError):
    """Raised when the configured process is unavailable."""


class AmbiguousProcessError(LookupError):
    """Raised when more than one configured process is running."""


class ExecutableNotFoundError(LookupError):
    """Raised when the configured executable/module is unavailable."""


class ExecutableIdentityError(LookupError):
    """Raised when live discovery resolves a different executable identity."""


class UnsupportedOperatingSystemError(RuntimeError):
    """Raised when live Windows validation is requested on another platform."""


@dataclass(frozen=True)
class BuildProfile:
    """Minimum metadata required to identify one exact executable build."""

    format_version: int
    label: str
    process_name: str
    module_name: str
    executable_size: int
    executable_sha256: str

    @classmethod
    def load(cls, path: Path) -> "BuildProfile":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ProfileFormatError(f"Could not read build profile: {exc}") from exc
        if not isinstance(raw, dict):
            raise ProfileFormatError("Build profile root must be an object.")
        return cls.parse(raw)

    @classmethod
    def parse(cls, raw: Mapping[str, object]) -> "BuildProfile":
        required = {
            "format_version", "process_name", "module_name",
            "executable_size", "executable_sha256",
        }
        allowed = required | {"label"}
        unknown = sorted(str(name) for name in raw if name not in allowed)
        if unknown:
            raise ProfileFormatError(
                f"Build profile contains unknown fields: {', '.join(unknown)}."
            )
        missing = sorted(required.difference(raw))
        if missing:
            raise ProfileFormatError(
                f"Build profile is missing required fields: {', '.join(missing)}."
            )
        if raw["format_version"] != 1:
            raise ProfileFormatError("Unsupported build profile format version.")
        strings: dict[str, str] = {}
        for name in ("process_name", "module_name"):
            value = raw[name]
            if not isinstance(value, str) or not value.strip():
                raise ProfileFormatError(f"Build profile {name} must be non-empty text.")
            strings[name] = value.strip()
        label = raw.get("label", strings["module_name"])
        if not isinstance(label, str) or not label.strip():
            raise ProfileFormatError("Build profile label must be non-empty text.")
        size = raw["executable_size"]
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ProfileFormatError(
                "Build profile executable_size must be a positive integer."
            )
        digest = raw["executable_sha256"]
        if not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(digest.lower()):
            raise ProfileFormatError(
                "Build profile executable_sha256 must be a 64-character hex digest."
            )
        return cls(
            format_version=1,
            label=label.strip(),
            process_name=strings["process_name"],
            module_name=strings["module_name"],
            executable_size=size,
            executable_sha256=digest.lower(),
        )


@dataclass(frozen=True)
class ExecutableIdentity:
    process_id: int
    process_name: str
    module_name: str
    path: Path
    creation_time: int | None = None
    module_base: int | None = None


class ExecutableLocator(Protocol):
    def locate(self, process_name: str, module_name: str) -> ExecutableIdentity: ...


class ValidationReason(str, Enum):
    NOT_CONFIGURED = "No approved build profile is configured"
    EXACT_MATCH = "Executable size and SHA-256 match"
    UNSUPPORTED_OS = "Live build validation requires Windows"
    PROFILE_MALFORMED = "Build profile is malformed"
    PROCESS_MISSING = "Configured process is unavailable"
    PROCESS_AMBIGUOUS = "Multiple configured processes are running"
    EXECUTABLE_MISSING = "Configured executable is unavailable"
    IDENTITY_MISMATCH = "Discovered executable identity does not match"
    WRONG_SIZE = "Executable size does not match"
    WRONG_HASH = "Executable SHA-256 does not match"
    ACCESS_FAILURE = "Read-only process access failed"
    UNEXPECTED_FAILURE = "Unexpected validation failure"


@dataclass(frozen=True)
class BuildValidationResult:
    state: BuildValidationState
    reason: ValidationReason
    detail: str
    build_label: str = "No build profile loaded"
    identity: ExecutableIdentity | None = None
    executable_sha256: str | None = None

    @property
    def accepted(self) -> bool:
        return self.state is BuildValidationState.VALIDATED

    @classmethod
    def not_configured(cls) -> "BuildValidationResult":
        return cls(
            state=BuildValidationState.NOT_CONNECTED,
            reason=ValidationReason.NOT_CONFIGURED,
            detail=(
                "Offline contracts are available, but no reviewed exact-build "
                "profile is present in this milestone."
            ),
        )


@dataclass
class BuildValidationSession:
    """A result plus the optional process handle owned by that result."""

    result: BuildValidationResult
    process: OwnedReadOnlyProcess | None = None

    def close(self) -> None:
        process = self.process
        if process is None:
            return
        self.process = None
        process.close()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_build(
    profile_path: Path,
    locator: ExecutableLocator,
    handle_backend: ReadOnlyHandleBackend,
) -> BuildValidationSession:
    """Validate an injected executable identity and fail closed on every error."""

    try:
        profile = BuildProfile.load(profile_path)
    except ProfileFormatError as exc:
        return _refusal(ValidationReason.PROFILE_MALFORMED, str(exc))
    except Exception as exc:
        return _error(f"Build profile loading failed: {exc}", "Unknown build")
    return validate_loaded_profile(profile, locator, handle_backend)


def validate_loaded_profile(
    profile: BuildProfile,
    locator: ExecutableLocator,
    handle_backend: ReadOnlyHandleBackend,
) -> BuildValidationSession:
    """Validate one already parsed exact-build profile through injected services."""

    if type(profile) is not BuildProfile:
        return _error("Loaded build profile has an invalid type.", "Unknown build")
    try:
        identity = locator.locate(profile.process_name, profile.module_name)
    except UnsupportedOperatingSystemError as exc:
        return _refusal(ValidationReason.UNSUPPORTED_OS, str(exc), profile.label)
    except ProcessNotFoundError as exc:
        return _refusal(ValidationReason.PROCESS_MISSING, str(exc), profile.label)
    except AmbiguousProcessError as exc:
        return _refusal(ValidationReason.PROCESS_AMBIGUOUS, str(exc), profile.label)
    except ExecutableNotFoundError as exc:
        return _refusal(ValidationReason.EXECUTABLE_MISSING, str(exc), profile.label)
    except ExecutableIdentityError as exc:
        return _refusal(ValidationReason.IDENTITY_MISMATCH, str(exc), profile.label)
    except ProcessAccessError as exc:
        return _refusal(ValidationReason.ACCESS_FAILURE, str(exc), profile.label)
    except Exception as exc:
        return _error(f"Executable discovery failed: {exc}", profile.label)

    process: OwnedReadOnlyProcess | None = None
    try:
        if (
            identity.process_id <= 0
            or identity.process_name.casefold() != profile.process_name.casefold()
            or identity.module_name.casefold() != profile.module_name.casefold()
            or not _valid_module_base(identity.module_base)
        ):
            return _refusal(
                ValidationReason.IDENTITY_MISMATCH,
                "Discovery returned a different process or module identity.",
                profile.label,
                identity,
            )
        process = OwnedReadOnlyProcess.open(handle_backend, identity.process_id)
        process.verify_identity(identity)
        if not identity.path.is_file():
            return _close_before_return(process, _refusal(
                ValidationReason.EXECUTABLE_MISSING,
                f"Executable does not exist: {identity.path}",
                profile.label, identity,
            ))
        actual_size = identity.path.stat().st_size
        if actual_size != profile.executable_size:
            return _close_before_return(process, _refusal(
                ValidationReason.WRONG_SIZE,
                f"Actual size {actual_size}; expected {profile.executable_size}.",
                profile.label, identity,
            ))
        actual_hash = file_sha256(identity.path)
        if actual_hash != profile.executable_sha256:
            return _close_before_return(process, _refusal(
                ValidationReason.WRONG_HASH,
                f"Actual SHA-256 {actual_hash}; expected {profile.executable_sha256}.",
                profile.label, identity,
            ))
        process.verify_identity(identity)
    except ExecutableIdentityError as exc:
        return _close_before_return(process, _refusal(
            ValidationReason.IDENTITY_MISMATCH, str(exc), profile.label, identity
        ))
    except ExecutableNotFoundError as exc:
        return _close_before_return(process, _refusal(
            ValidationReason.EXECUTABLE_MISSING, str(exc), profile.label, identity
        ))
    except ProcessAccessError as exc:
        return _close_before_return(process, _refusal(
            ValidationReason.ACCESS_FAILURE, str(exc), profile.label, identity
        ))
    except (OSError, ValueError) as exc:
        return _close_before_return(process, _refusal(
            ValidationReason.EXECUTABLE_MISSING,
            f"Could not inspect executable: {exc}",
            profile.label, identity,
        ))
    except Exception as exc:
        return _close_before_return(
            process, _error(f"Validation failed: {exc}", profile.label, identity)
        )

    return BuildValidationSession(
        result=BuildValidationResult(
            state=BuildValidationState.VALIDATED,
            reason=ValidationReason.EXACT_MATCH,
            detail="Exact executable identity accepted; combat state remains unavailable.",
            build_label=profile.label,
            identity=identity,
            executable_sha256=profile.executable_sha256,
        ),
        process=process,
    )


def _valid_module_base(module_base: object) -> bool:
    return (
        isinstance(module_base, int)
        and not isinstance(module_base, bool)
        and 0 < module_base <= _MAX_UINT64
    )


def _close_before_return(
    process: OwnedReadOnlyProcess | None,
    session: BuildValidationSession,
) -> BuildValidationSession:
    if process is None:
        return session
    try:
        process.close()
    except Exception as exc:
        return _error(
            f"Process handle cleanup failed after refusal: {exc}",
            session.result.build_label,
            session.result.identity,
        )
    return session


def _refusal(
    reason: ValidationReason,
    detail: str,
    build_label: str = "No build profile loaded",
    identity: ExecutableIdentity | None = None,
) -> BuildValidationSession:
    return BuildValidationSession(BuildValidationResult(
        state=BuildValidationState.REFUSED,
        reason=reason,
        detail=detail,
        build_label=build_label,
        identity=identity,
    ))


def _error(
    detail: str,
    build_label: str,
    identity: ExecutableIdentity | None = None,
) -> BuildValidationSession:
    return BuildValidationSession(BuildValidationResult(
        state=BuildValidationState.ERROR,
        reason=ValidationReason.UNEXPECTED_FAILURE,
        detail=detail,
        build_label=build_label,
        identity=identity,
    ))
