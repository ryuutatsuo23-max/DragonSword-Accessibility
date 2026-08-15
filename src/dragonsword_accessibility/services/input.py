"""Typed, allowlisted, foreground-only game-input boundary."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from enum import Enum
import sys
from threading import RLock
import time
from typing import Callable, Protocol

from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    ExecutableIdentity,
    ExecutableLocator,
)
from dragonsword_accessibility.models import (
    BasicAttackProposal,
    CombatAction,
    ForegroundFactState,
    TargetLockFactState,
)
from dragonsword_accessibility.services.windows_coordination import (
    ForegroundCheckResult,
    ForegroundCheckStatus,
    ForegroundIdentityService,
)


class InputUnavailableError(RuntimeError):
    """Raised when a caller attempts input through a disabled service."""


class KeyboardLayout(str, Enum):
    """Explicit logical keyboard-layout identities for future action presets."""

    QWERTY = "qwerty"
    AZERTY = "azerty"


class PhysicalInputKind(str, Enum):
    LEFT_MOUSE_BUTTON = "Left mouse button"


@dataclass(frozen=True)
class ActionBindingPreset:
    """Closed action preset; it deliberately contains no caller-selected key data."""

    keyboard_layout: KeyboardLayout
    basic_attack_kind: PhysicalInputKind = PhysicalInputKind.LEFT_MOUSE_BUTTON
    basic_attack_layout_dependent: bool = False

    def __post_init__(self) -> None:
        if type(self.keyboard_layout) is not KeyboardLayout:
            raise TypeError("keyboard_layout must be a KeyboardLayout")
        if self.basic_attack_kind is not PhysicalInputKind.LEFT_MOUSE_BUTTON:
            raise ValueError("BASIC_ATTACK must remain the fixed left mouse button")
        if self.basic_attack_layout_dependent is not False:
            raise ValueError("BASIC_ATTACK is layout-independent")


@dataclass(frozen=True)
class ControlledInputAuthority:
    """One current proposal plus the fresh facts that authorize only that proposal."""

    proposal: BasicAttackProposal
    target_state: TargetLockFactState
    target_observed_at_ns: int
    target_maximum_age_ns: int
    foreground_state: ForegroundFactState
    foreground_checked_at_ns: int
    foreground_maximum_age_ns: int

    def __post_init__(self) -> None:
        if type(self.proposal) is not BasicAttackProposal:
            raise TypeError("proposal must be a BasicAttackProposal")
        if type(self.target_state) is not TargetLockFactState:
            raise TypeError("target_state must be a TargetLockFactState")
        if type(self.foreground_state) is not ForegroundFactState:
            raise TypeError("foreground_state must be a ForegroundFactState")
        for name in (
            "target_observed_at_ns",
            "target_maximum_age_ns",
            "foreground_checked_at_ns",
            "foreground_maximum_age_ns",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a nonnegative integer")
        if self.target_maximum_age_ns <= 0 or self.foreground_maximum_age_ns <= 0:
            raise ValueError("fact maximum ages must be positive")


@dataclass(frozen=True)
class ControlledInputRequest:
    """The only accepted production request shape."""

    proposal: BasicAttackProposal

    def __post_init__(self) -> None:
        if type(self.proposal) is not BasicAttackProposal:
            raise TypeError("proposal must be a BasicAttackProposal")


class ControlledInputReason(str, Enum):
    DELIVERED = "One complete BASIC_ATTACK click delivered"
    SERVICE_UNAVAILABLE = "Controlled input service unavailable"
    AUTHORITY_UNAVAILABLE = "Current input authority unavailable"
    REQUEST_MALFORMED = "Typed action request malformed"
    ACTION_REFUSED = "Action is not allowlisted"
    GENERATION_MISMATCH = "Action generations do not match current authority"
    TARGET_NOT_PRESENT = "Current target fact is not present"
    TARGET_STALE = "Current target fact is stale"
    FOREGROUND_STALE = "Current foreground fact is stale"
    PROCESS_CHANGED = "Target process changed"
    FOREGROUND_MISMATCH = "DragonSword is not the foreground process"
    ACTION_LIMIT_REACHED = "One-action launch limit reached"
    DELIVERY_FAILED = "Native click delivery failed"
    PARTIAL_DELIVERY = "Native click delivery was partial"
    SHUTDOWN = "Input authority revoked"


@dataclass(frozen=True)
class ControlledInputResult:
    delivered: bool
    emergency_shutdown_required: bool
    reason: ControlledInputReason

    def __post_init__(self) -> None:
        if type(self.delivered) is not bool:
            raise TypeError("delivered must be a bool")
        if type(self.emergency_shutdown_required) is not bool:
            raise TypeError("emergency_shutdown_required must be a bool")
        if type(self.reason) is not ControlledInputReason:
            raise TypeError("reason must be a ControlledInputReason")
        if self.delivered != (self.reason is ControlledInputReason.DELIVERED):
            raise ValueError("delivered must match its categorical reason")


class ControlledInputService(Protocol):
    @property
    def available(self) -> bool: ...

    @property
    def allowed_actions(self) -> frozenset[str]: ...

    def replace_authority(self, authority: ControlledInputAuthority | None) -> bool: ...

    def send(self, request: ControlledInputRequest) -> ControlledInputResult: ...

    def emergency_stop(self) -> None: ...

    def close(self) -> None: ...


class DisabledInputService:
    """Input-free implementation retained by plain startup and dry run."""

    @property
    def available(self) -> bool:
        return False

    @property
    def allowed_actions(self) -> frozenset[str]:
        return frozenset()

    def replace_authority(self, authority: ControlledInputAuthority | None) -> bool:
        return False

    def send(self, request: ControlledInputRequest) -> ControlledInputResult:
        raise InputUnavailableError("Input is unavailable; typed action refused.")

    def emergency_stop(self) -> None:
        return None

    def close(self) -> None:
        return None


class _MouseSender(Protocol):
    def supported(self) -> bool: ...

    def send_left_click(self) -> int: ...

    def release_left_button(self) -> int: ...


_INPUT_MOUSE = 0
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_BASIC_ATTACK_HOLD_SECONDS = 0.035


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = (
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", wintypes.WPARAM),
    )


class _INPUT_UNION(ctypes.Union):
    _fields_ = (("mi", _MOUSEINPUT),)


class _INPUT(ctypes.Structure):
    _anonymous_ = ("payload",)
    _fields_ = (("type", wintypes.DWORD), ("payload", _INPUT_UNION))


class WindowsLeftClickSender:
    """Emit only a fixed left-button down/up transaction through SendInput."""

    def __init__(
        self,
        *,
        platform: str | None = None,
        api: object | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if not callable(sleeper):
            raise TypeError("sleeper must be callable")
        self._supported = (platform or sys.platform) == "win32"
        self._api = api
        self._sleeper = sleeper
        if self._supported and self._api is None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SendInput.argtypes = [
                wintypes.UINT,
                ctypes.POINTER(_INPUT),
                ctypes.c_int,
            ]
            user32.SendInput.restype = wintypes.UINT
            self._api = user32

    def supported(self) -> bool:
        return self._supported and self._api is not None

    def send_left_click(self) -> int:
        if not self.supported():
            return 0
        down = self._mouse_event(_MOUSEEVENTF_LEFTDOWN)
        down_delivered = int(
            self._api.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INPUT))
        )
        if down_delivered != 1:
            return down_delivered
        hold_completed = False
        try:
            self._sleeper(_BASIC_ATTACK_HOLD_SECONDS)
            hold_completed = True
        finally:
            up = self._mouse_event(_MOUSEEVENTF_LEFTUP)
            up_delivered = int(
                self._api.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INPUT))
            )
        if not hold_completed:
            return -1
        return down_delivered + up_delivered

    def release_left_button(self) -> int:
        if not self.supported():
            return 0
        event = self._mouse_event(_MOUSEEVENTF_LEFTUP)
        return int(self._api.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT)))

    @staticmethod
    def _mouse_event(flags: int) -> _INPUT:
        return _INPUT(
            type=_INPUT_MOUSE,
            payload=_INPUT_UNION(
                mi=_MOUSEINPUT(0, 0, 0, flags, 0, 0),
            ),
        )


class ControlledBasicAttackInputService:
    """Own the sole fixed BASIC_ATTACK input path and ephemeral authority."""

    _ALLOWLIST = frozenset({CombatAction.BASIC_ATTACK.value})

    def __init__(
        self,
        binding: ActionBindingPreset,
        *,
        sender: _MouseSender | None = None,
        clock: Callable[[], int] = time.monotonic_ns,
        one_action_limit: bool = True,
    ) -> None:
        if type(binding) is not ActionBindingPreset:
            raise TypeError("binding must be an ActionBindingPreset")
        if not callable(clock):
            raise TypeError("clock must be callable")
        if type(one_action_limit) is not bool:
            raise TypeError("one_action_limit must be a bool")
        self._binding = binding
        # The production native boundary is constructed only after the P2/P3
        # owner has acquired and claimed the protected live lifecycle.
        self._sender = sender
        self._clock = clock
        self._one_action_limit = one_action_limit
        self._profile: BuildProfile | None = None
        self._locator: ExecutableLocator | None = None
        self._foreground: ForegroundIdentityService | None = None
        self._authority: ControlledInputAuthority | None = None
        self._authority_identity: ExecutableIdentity | None = None
        self._delivered_count = 0
        self._revoked = False
        self._closed = False
        self._sending = False
        self._lock = RLock()

    @property
    def binding(self) -> ActionBindingPreset:
        return self._binding

    @property
    def delivered_count(self) -> int:
        with self._lock:
            return self._delivered_count

    @property
    def available(self) -> bool:
        with self._lock:
            return (
                not self._closed
                and not self._revoked
                and (not self._one_action_limit or self._delivered_count == 0)
                and self._profile is not None
                and self._locator is not None
                and self._foreground is not None
                and self._sender is not None
                and self._sender.supported() is True
            )

    @property
    def allowed_actions(self) -> frozenset[str]:
        return self._ALLOWLIST

    def configure_target(
        self,
        profile: BuildProfile,
        locator: ExecutableLocator,
        foreground: ForegroundIdentityService,
    ) -> None:
        with self._lock:
            if (
                self._profile is not None
                or self._closed
                or type(profile) is not BuildProfile
                or not callable(getattr(locator, "locate", None))
                or not callable(getattr(foreground, "check", None))
            ):
                raise RuntimeError("Controlled input target configuration refused.")
            self._profile = profile
            self._locator = locator
            self._foreground = foreground
            if self._sender is None:
                self._sender = WindowsLeftClickSender()

    def replace_authority(self, authority: ControlledInputAuthority | None) -> bool:
        with self._lock:
            self._authority = None
            self._authority_identity = None
            if authority is None:
                return True
            if type(authority) is not ControlledInputAuthority or not self.available:
                return False
            proposal = authority.proposal
            if (
                proposal.action is not CombatAction.BASIC_ATTACK
                or authority.target_state is not TargetLockFactState.PRESENT
                or authority.foreground_state is not ForegroundFactState.MATCHED
            ):
                return False
            profile = self._profile
            locator = self._locator
            assert profile is not None and locator is not None
            try:
                identity = locator.locate(profile.process_name, profile.module_name)
            except Exception:
                return False
            if not self._identity_matches_profile(identity, profile):
                return False
            self._authority = authority
            self._authority_identity = identity
            return True

    def send(self, request: ControlledInputRequest) -> ControlledInputResult:
        with self._lock:
            if type(request) is not ControlledInputRequest:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.REQUEST_MALFORMED)
            if self._one_action_limit and self._delivered_count != 0:
                self._revoke_locked()
                return self._result(ControlledInputReason.ACTION_LIMIT_REACHED)
            if not self.available or self._sending:
                self._revoke_locked()
                return self._result(ControlledInputReason.SERVICE_UNAVAILABLE)
            authority = self._authority
            baseline = self._authority_identity
            if authority is None or baseline is None:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.AUTHORITY_UNAVAILABLE)
            if request.proposal != authority.proposal:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.GENERATION_MISMATCH)
            if request.proposal.action is not CombatAction.BASIC_ATTACK:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.ACTION_REFUSED)
            now_ns = self._now()
            if now_ns is None:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.SERVICE_UNAVAILABLE)
            if authority.target_state is not TargetLockFactState.PRESENT:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.TARGET_NOT_PRESENT)
            if (
                now_ns < authority.target_observed_at_ns
                or now_ns - authority.target_observed_at_ns
                > authority.target_maximum_age_ns
            ):
                self._clear_authority_locked()
                return self._result(ControlledInputReason.TARGET_STALE)
            if (
                authority.foreground_state is not ForegroundFactState.MATCHED
                or now_ns < authority.foreground_checked_at_ns
                or now_ns - authority.foreground_checked_at_ns
                > authority.foreground_maximum_age_ns
                or now_ns > request.proposal.expires_at_ns
            ):
                self._clear_authority_locked()
                return self._result(ControlledInputReason.FOREGROUND_STALE)
            profile = self._profile
            locator = self._locator
            foreground = self._foreground
            assert profile is not None and locator is not None and foreground is not None
            try:
                current = locator.locate(profile.process_name, profile.module_name)
            except Exception:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.PROCESS_CHANGED)
            if current != baseline:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.PROCESS_CHANGED)
            try:
                foreground_result = foreground.check(current.process_id)
            except Exception:
                foreground_result = None
            if (
                type(foreground_result) is not ForegroundCheckResult
                or foreground_result.status is not ForegroundCheckStatus.MATCHED
            ):
                self._clear_authority_locked()
                return self._result(ControlledInputReason.FOREGROUND_MISMATCH)
            final_now_ns = self._now()
            if final_now_ns is None:
                self._clear_authority_locked()
                return self._result(ControlledInputReason.SERVICE_UNAVAILABLE)
            if (
                final_now_ns < authority.target_observed_at_ns
                or final_now_ns - authority.target_observed_at_ns
                > authority.target_maximum_age_ns
            ):
                self._clear_authority_locked()
                return self._result(ControlledInputReason.TARGET_STALE)
            if (
                final_now_ns < authority.foreground_checked_at_ns
                or final_now_ns - authority.foreground_checked_at_ns
                > authority.foreground_maximum_age_ns
                or final_now_ns > request.proposal.expires_at_ns
            ):
                self._clear_authority_locked()
                return self._result(ControlledInputReason.FOREGROUND_STALE)

            # Consume authority before native delivery so stale or reentrant callbacks
            # cannot replay the transaction.
            self._authority = None
            self._authority_identity = None
            self._sending = True
            sender = self._sender
            assert sender is not None
            try:
                delivered = sender.send_left_click()
            except Exception:
                delivered = -1
            self._sending = False
            if delivered == 2:
                if self._one_action_limit:
                    self._delivered_count = 1
                self._revoked = self._one_action_limit
                return self._result(ControlledInputReason.DELIVERED)
            self._revoked = True
            if delivered == 1:
                try:
                    sender.release_left_button()
                except Exception:
                    pass
                return self._result(
                    ControlledInputReason.PARTIAL_DELIVERY,
                    emergency=True,
                )
            if delivered != 0:
                try:
                    sender.release_left_button()
                except Exception:
                    pass
            return self._result(
                ControlledInputReason.DELIVERY_FAILED,
                emergency=True,
            )

    def emergency_stop(self) -> None:
        with self._lock:
            self._revoke_locked()

    def close(self) -> None:
        with self._lock:
            self._revoke_locked()
            self._closed = True

    def _revoke_locked(self) -> None:
        self._clear_authority_locked()
        self._revoked = True

    def _clear_authority_locked(self) -> None:
        self._authority = None
        self._authority_identity = None

    def _now(self) -> int | None:
        try:
            value = self._clock()
        except Exception:
            return None
        return value if type(value) is int and value >= 0 else None

    @staticmethod
    def _identity_matches_profile(
        identity: ExecutableIdentity,
        profile: BuildProfile,
    ) -> bool:
        return (
            type(identity) is ExecutableIdentity
            and identity.process_id > 0
            and identity.process_name.casefold() == profile.process_name.casefold()
            and identity.module_name.casefold() == profile.module_name.casefold()
            and identity.path.name.casefold() == profile.module_name.casefold()
        )

    @staticmethod
    def _result(
        reason: ControlledInputReason,
        *,
        emergency: bool = False,
    ) -> ControlledInputResult:
        return ControlledInputResult(
            reason is ControlledInputReason.DELIVERED,
            emergency,
            reason,
        )
