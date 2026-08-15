from __future__ import annotations

import ast
from contextlib import redirect_stderr
from dataclasses import FrozenInstanceError, fields
import io
import os
from pathlib import Path
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import build_engine, parse_args
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.active_slot import (
    ActiveSlotObservationProfile,
    observe_active_slot,
)
from dragonsword_accessibility.memory.build_validation import (
    BuildValidationResult,
    BuildValidationSession,
    ExecutableIdentity,
    ValidationReason,
)
from dragonsword_accessibility.memory.process import OwnedReadOnlyProcess
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationReason,
    ReadPathVerificationResult,
)
from dragonsword_accessibility.memory.reader import (
    MemoryReadReason,
    MemoryReadResult,
    MemoryReadState,
)
from dragonsword_accessibility.memory.target_lock import (
    TargetObservationProfile,
    TargetObservationProfileFormatError,
    observe_target_lock,
)
from dragonsword_accessibility.models import (
    ActiveSlotObservationState,
    BuildValidationState,
    ReadPathVerificationState,
    TargetLockObservationReason,
    TargetLockObservationResult,
    TargetLockObservationState,
)
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.ui.main_window import MainWindow


MODULE_BASE = 0x10000000
BUILD_DIGEST = "a" * 64
WORLD = 0x20000000
GAME_INSTANCE = 0x20001000
LOCAL_PLAYERS_DATA = 0x20002000
LOCAL_PLAYER = 0x20003000
CONTROLLER = 0x20004000
PARTY = (0x20005000, 0x20006000, 0x20007000)
TARGET_COMPONENTS = (0x20008000, 0x20009000, 0x2000A000)
TARGETS = (0x2000B000, 0x2000C000, 0x2000D000)


def _pointer(value: int) -> bytes:
    return value.to_bytes(8, "little", signed=False)


class SyntheticProcessBackend:
    def __init__(self) -> None:
        self.handle = object()
        self.closed_handles: list[object] = []

    def close_handle(self, handle: object) -> None:
        self.closed_handles.append(handle)


class SyntheticMemoryReader:
    def __init__(self, payloads: dict[tuple[int, int], bytes]) -> None:
        self.payloads = payloads
        self.read_calls: list[tuple[int, int]] = []
        self.overrides: dict[tuple[int, int], MemoryReadResult] = {}
        self._address_counts: dict[int, int] = {}

    def read(self, address: int, length: int) -> MemoryReadResult:
        self.read_calls.append((address, length))
        occurrence = self._address_counts.get(address, 0) + 1
        self._address_counts[address] = occurrence
        override = self.overrides.get((address, occurrence))
        if override is not None:
            return override
        data = self.payloads.get((address, length))
        if data is None:
            return MemoryReadResult(
                MemoryReadState.ERROR,
                MemoryReadReason.BACKEND_FAILURE,
                "Synthetic mapping is missing.",
            )
        return MemoryReadResult(
            MemoryReadState.SUCCESS,
            MemoryReadReason.EXACT_READ,
            f"Read exactly {length} bytes.",
            data,
        )


def _success(data: bytes) -> MemoryReadResult:
    return MemoryReadResult(
        MemoryReadState.SUCCESS,
        MemoryReadReason.EXACT_READ,
        "Synthetic override.",
        data,
    )


class TargetLockObservationTests(unittest.TestCase):
    def test_reason_enum_names_and_values_are_exact(self) -> None:
        expected = (
            "NOT_REQUESTED",
            "TARGET_PRESENT",
            "TARGET_ABSENT",
            "ACTIVE_PREREQUISITE_CHANGED",
            "TARGET_EVIDENCE_CHANGED",
            "OBSERVATION_UNAVAILABLE",
            "PARTIAL_READ",
            "POINTER_OR_COMPONENT_UNAVAILABLE",
            "PREREQUISITE_REFUSED",
            "READER_REFUSED",
            "BUILD_OR_PROFILE_REFUSED",
            "BACKEND_ERROR",
            "UNEXPECTED_ERROR",
        )
        self.assertEqual(
            tuple(TargetLockObservationReason.__members__), expected
        )
        self.assertEqual(
            tuple(reason.value for reason in TargetLockObservationReason), expected
        )

    def test_result_contract_is_immutable_and_has_exact_public_fields(self) -> None:
        result = TargetLockObservationResult.not_requested()
        self.assertEqual(
            [field.name for field in fields(result)],
            ["status", "target_present", "evidence", "reason", "reason_code"],
        )
        self.assertIs(
            result.reason_code, TargetLockObservationReason.NOT_REQUESTED
        )
        with self.assertRaises(FrozenInstanceError):
            result.reason_code = TargetLockObservationReason.UNEXPECTED_ERROR  # type: ignore[misc]

    def test_legacy_four_argument_construction_derives_coarse_safe_codes(self) -> None:
        cases = (
            (
                TargetLockObservationState.NOT_REQUESTED,
                None,
                TargetLockObservationReason.NOT_REQUESTED,
            ),
            (
                TargetLockObservationState.OBSERVED,
                True,
                TargetLockObservationReason.TARGET_PRESENT,
            ),
            (
                TargetLockObservationState.OBSERVED,
                False,
                TargetLockObservationReason.TARGET_ABSENT,
            ),
            (
                TargetLockObservationState.UNAVAILABLE,
                None,
                TargetLockObservationReason.OBSERVATION_UNAVAILABLE,
            ),
            (
                TargetLockObservationState.REFUSED,
                None,
                TargetLockObservationReason.PREREQUISITE_REFUSED,
            ),
            (
                TargetLockObservationState.ERROR,
                None,
                TargetLockObservationReason.UNEXPECTED_ERROR,
            ),
        )
        for status, target_present, expected_reason in cases:
            with self.subTest(status=status, target_present=target_present):
                result = TargetLockObservationResult(
                    status, target_present, "Legacy evidence.", "Legacy reason."
                )
                self.assertIs(result.reason_code, expected_reason)

    def test_explicit_five_argument_construction_accepts_only_coherent_matrix(self) -> None:
        coherent = {
            (
                TargetLockObservationState.NOT_REQUESTED,
                None,
                TargetLockObservationReason.NOT_REQUESTED,
            ),
            (
                TargetLockObservationState.OBSERVED,
                True,
                TargetLockObservationReason.TARGET_PRESENT,
            ),
            (
                TargetLockObservationState.OBSERVED,
                False,
                TargetLockObservationReason.TARGET_ABSENT,
            ),
            *(
                (
                    TargetLockObservationState.UNAVAILABLE,
                    None,
                    reason_code,
                )
                for reason_code in (
                    TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED,
                    TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
                    TargetLockObservationReason.OBSERVATION_UNAVAILABLE,
                    TargetLockObservationReason.PARTIAL_READ,
                    TargetLockObservationReason.POINTER_OR_COMPONENT_UNAVAILABLE,
                )
            ),
            *(
                (TargetLockObservationState.REFUSED, None, reason_code)
                for reason_code in (
                    TargetLockObservationReason.PREREQUISITE_REFUSED,
                    TargetLockObservationReason.READER_REFUSED,
                    TargetLockObservationReason.BUILD_OR_PROFILE_REFUSED,
                )
            ),
            *(
                (TargetLockObservationState.ERROR, None, reason_code)
                for reason_code in (
                    TargetLockObservationReason.BACKEND_ERROR,
                    TargetLockObservationReason.UNEXPECTED_ERROR,
                )
            ),
        }
        for status in TargetLockObservationState:
            for target_present in (None, False, True):
                for reason_code in TargetLockObservationReason:
                    values = (status, target_present, reason_code)
                    with self.subTest(values=values):
                        if values in coherent:
                            result = TargetLockObservationResult(
                                status,
                                target_present,
                                "Typed evidence.",
                                "Typed reason.",
                                reason_code,
                            )
                            self.assertIs(result.reason_code, reason_code)
                        else:
                            with self.assertRaises(ValueError):
                                TargetLockObservationResult(
                                    status,
                                    target_present,
                                    "Typed evidence.",
                                    "Typed reason.",
                                    reason_code,
                                )

    def test_result_rejects_strict_type_impostors(self) -> None:
        invalid = (
            (
                ActiveSlotObservationState.CONFIRMED,
                None,
                "Evidence.",
                "Reason.",
                TargetLockObservationReason.NOT_REQUESTED,
            ),
            (
                TargetLockObservationState.OBSERVED,
                1,
                "Evidence.",
                "Reason.",
                TargetLockObservationReason.TARGET_PRESENT,
            ),
            (
                TargetLockObservationState.OBSERVED,
                "yes",
                "Evidence.",
                "Reason.",
                TargetLockObservationReason.TARGET_PRESENT,
            ),
            (
                TargetLockObservationState.NOT_REQUESTED,
                None,
                True,
                "Reason.",
                TargetLockObservationReason.NOT_REQUESTED,
            ),
            (
                TargetLockObservationState.NOT_REQUESTED,
                None,
                "Evidence.",
                1,
                TargetLockObservationReason.NOT_REQUESTED,
            ),
            (
                TargetLockObservationState.NOT_REQUESTED,
                None,
                "Evidence.",
                "Reason.",
                "NOT_REQUESTED",
            ),
            (
                TargetLockObservationState.NOT_REQUESTED,
                None,
                "Evidence.",
                "Reason.",
                None,
            ),
            (
                TargetLockObservationState.NOT_REQUESTED,
                None,
                "Evidence.",
                "Reason.",
                ActiveSlotObservationState.NOT_REQUESTED,
            ),
        )
        for values in invalid:
            with self.subTest(values=values):
                with self.assertRaises(TypeError):
                    TargetLockObservationResult(*values)  # type: ignore[arg-type]

    def test_project_owned_result_construction_is_explicit(self) -> None:
        source_path = (
            Path(__file__).parents[1]
            / "src"
            / "dragonsword_accessibility"
            / "memory"
            / "target_lock.py"
        )
        calls = [
            node
            for node in ast.walk(ast.parse(source_path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "TargetLockObservationResult"
        ]
        self.assertEqual(len(calls), 5)
        for call in calls:
            with self.subTest(line=call.lineno):
                keyword_names = {keyword.arg for keyword in call.keywords}
                self.assertTrue(
                    len(call.args) >= 5 or "reason_code" in keyword_names
                )

        self.assertIs(
            TargetLockObservationResult.not_requested().reason_code,
            TargetLockObservationReason.NOT_REQUESTED,
        )
        self.assertIs(
            TargetLockObservationResult.refused("Synthetic refusal.").reason_code,
            TargetLockObservationReason.PREREQUISITE_REFUSED,
        )

    def _active_profile(self) -> ActiveSlotObservationProfile:
        return ActiveSlotObservationProfile.parse({
            "format_version": 1,
            "build_executable_sha256": BUILD_DIGEST,
            "gworld_rva": "0x100",
            "current_pc_index_base": 0,
            "offsets": {
                "world_owning_game_instance": "0x120",
                "game_instance_local_players": "0x128",
                "local_player_player_controller": "0x130",
                "controller_pawn": "0x138",
                "controller_acknowledged_pawn": "0x140",
                "controller_current_pc_index": "0x148",
                "controller_first_pc": "0x150",
                "controller_second_pc": "0x158",
                "controller_third_pc": "0x160",
            },
        })

    def _target_profile_raw(self) -> dict[str, object]:
        return {
            "format_version": 1,
            "label": "Synthetic build target lock",
            "build_executable_sha256": BUILD_DIGEST,
            "offsets": {
                "field_character_targeting_component_v2": "0x168",
                "targeting_component_lock_on_target": "0x170",
            },
        }

    def _target_profile(self) -> TargetObservationProfile:
        return TargetObservationProfile.parse(self._target_profile_raw())

    def _session(
        self, *, accepted: bool = True, digest: str | None = BUILD_DIGEST
    ) -> tuple[BuildValidationSession, SyntheticProcessBackend]:
        backend = SyntheticProcessBackend()
        process = OwnedReadOnlyProcess(backend, 4242, backend.handle)
        result = BuildValidationResult(
            state=(
                BuildValidationState.VALIDATED
                if accepted
                else BuildValidationState.REFUSED
            ),
            reason=(
                ValidationReason.EXACT_MATCH
                if accepted
                else ValidationReason.WRONG_HASH
            ),
            detail="Synthetic build result.",
            build_label="Synthetic build",
            identity=ExecutableIdentity(
                process_id=4242,
                process_name="Synthetic.exe",
                module_name="Synthetic.exe",
                path=Path("Synthetic.exe"),
                module_base=MODULE_BASE,
            ),
            executable_sha256=digest,
        )
        return BuildValidationSession(result, process), backend

    def _verified(self) -> ReadPathVerificationResult:
        return ReadPathVerificationResult(
            ReadPathVerificationState.VERIFIED,
            ReadPathVerificationReason.PE_SIGNATURE_MATCH,
            "Synthetic read path verified.",
        )

    def _reader(
        self,
        *,
        slot: int = 1,
        target: int = TARGETS[0],
        component: int = TARGET_COMPONENTS[0],
        pawn: int | None = None,
        acknowledged_pawn: int | None = None,
        party: tuple[int, int, int] = PARTY,
    ) -> SyntheticMemoryReader:
        active = party[slot - 1]
        pawn_value = active if pawn is None else pawn
        acknowledged_value = active if acknowledged_pawn is None else acknowledged_pawn
        payloads = {
            (MODULE_BASE + 0x100, 8): _pointer(WORLD),
            (WORLD + 0x120, 8): _pointer(GAME_INSTANCE),
            (GAME_INSTANCE + 0x128, 12): _pointer(LOCAL_PLAYERS_DATA) + (
                1
            ).to_bytes(4, "little", signed=True),
            (LOCAL_PLAYERS_DATA, 8): _pointer(LOCAL_PLAYER),
            (LOCAL_PLAYER + 0x130, 8): _pointer(CONTROLLER),
            (CONTROLLER + 0x148, 1): bytes((slot - 1,)),
            (CONTROLLER + 0x138, 8): _pointer(pawn_value),
            (CONTROLLER + 0x140, 8): _pointer(acknowledged_value),
            (CONTROLLER + 0x150, 8): _pointer(party[0]),
            (CONTROLLER + 0x158, 8): _pointer(party[1]),
            (CONTROLLER + 0x160, 8): _pointer(party[2]),
            (active + 0x168, 8): _pointer(component),
        }
        if component:
            payloads[(component + 0x170, 8)] = _pointer(target)
        return SyntheticMemoryReader(payloads)

    def _observe(
        self,
        reader: SyntheticMemoryReader,
        *,
        session: BuildValidationSession | None = None,
        target_profile: TargetObservationProfile | None = None,
    ):
        owned_session, backend = self._session() if session is None else (session, None)
        result = observe_target_lock(
            owned_session,
            self._verified(),
            self._active_profile(),
            target_profile or self._target_profile(),
            lambda _: reader,
        )
        return result, owned_session, backend

    def test_target_profile_parsing_is_strict_and_allows_optional_label(self) -> None:
        raw = self._target_profile_raw()
        parsed = TargetObservationProfile.parse(raw)
        self.assertEqual(parsed.label, "Synthetic build target lock")
        self.assertEqual(
            parsed.offsets.field_character_targeting_component_v2, 0x168
        )
        raw.pop("label")
        self.assertEqual(
            TargetObservationProfile.parse(raw).label, "Target-lock observation"
        )

    def test_target_profile_rejects_unknown_missing_and_malformed_offsets(self) -> None:
        cases: list[dict[str, object]] = []
        unknown = self._target_profile_raw()
        unknown["target_class"] = "PrimitiveComponent"
        cases.append(unknown)
        unknown_offset = self._target_profile_raw()
        assert isinstance(unknown_offset["offsets"], dict)
        unknown_offset["offsets"]["extra"] = "0x10"
        cases.append(unknown_offset)
        missing = self._target_profile_raw()
        assert isinstance(missing["offsets"], dict)
        del missing["offsets"]["targeting_component_lock_on_target"]
        cases.append(missing)
        missing_digest = self._target_profile_raw()
        del missing_digest["build_executable_sha256"]
        cases.append(missing_digest)
        malformed_digest = self._target_profile_raw()
        malformed_digest["build_executable_sha256"] = "not-a-digest"
        cases.append(malformed_digest)
        for value in (True, 184, "-0x170", "0x0", "0x10000", "B8", "0xZZ"):
            malformed = self._target_profile_raw()
            assert isinstance(malformed["offsets"], dict)
            malformed["offsets"]["targeting_component_lock_on_target"] = value
            cases.append(malformed)
        for raw in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(TargetObservationProfileFormatError):
                    TargetObservationProfile.parse(raw)

    def test_build_profile_sha_mismatch_refuses_before_reader_creation(self) -> None:
        session, backend = self._session()
        raw = self._target_profile_raw()
        raw["build_executable_sha256"] = "b" * 64
        mismatched_profile = TargetObservationProfile.parse(raw)
        factory_calls: list[object] = []
        try:
            result = observe_target_lock(
                session,
                self._verified(),
                self._active_profile(),
                mismatched_profile,
                lambda value: factory_calls.append(value),
            )
            self.assertEqual(result.status, TargetLockObservationState.REFUSED)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.BUILD_OR_PROFILE_REFUSED,
            )
            self.assertEqual(factory_calls, [])
        finally:
            session.close()
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_stable_non_null_target_is_observed(self) -> None:
        reader = self._reader()
        result, session, backend = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.OBSERVED)
            self.assertIs(result.target_present, True)
            self.assertIs(
                result.reason_code, TargetLockObservationReason.TARGET_PRESENT
            )
            self.assertEqual(
                result.evidence,
                "Two complete samples agreed on one stable non-null target.",
            )
            self.assertEqual(
                result.reason,
                "This diagnostic does not identify or classify the target.",
            )
            self.assertEqual(len(reader.read_calls), 26)
            self.assertEqual(
                reader.read_calls.count((PARTY[0] + 0x168, 8)), 2
            )
            self.assertEqual(
                reader.read_calls.count((TARGET_COMPONENTS[0] + 0x170, 8)), 2
            )
        finally:
            session.close()
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_stable_null_target_is_observed(self) -> None:
        result, session, _ = self._observe(self._reader(target=0))
        try:
            self.assertEqual(result.status, TargetLockObservationState.OBSERVED)
            self.assertIs(result.target_present, False)
            self.assertIs(
                result.reason_code, TargetLockObservationReason.TARGET_ABSENT
            )
            self.assertEqual(
                result.evidence,
                "Two complete samples agreed on a stable active targeting component "
                "with no target.",
            )
            self.assertEqual(
                result.reason,
                "This diagnostic is not authoritative combat state.",
            )
        finally:
            session.close()

    def test_null_targeting_component_is_unavailable(self) -> None:
        result, session, _ = self._observe(self._reader(component=0))
        try:
            self.assertEqual(result.status, TargetLockObservationState.UNAVAILABLE)
            self.assertIsNone(result.target_present)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.POINTER_OR_COMPONENT_UNAVAILABLE,
            )
            self.assertIn("targeting component", result.reason)
        finally:
            session.close()

    def test_changed_active_slot_between_samples_is_unavailable(self) -> None:
        reader = self._reader(slot=1)
        reader.overrides[(CONTROLLER + 0x148, 2)] = _success(bytes((1,)))
        reader.overrides[(CONTROLLER + 0x138, 2)] = _success(_pointer(PARTY[1]))
        reader.overrides[(CONTROLLER + 0x140, 2)] = _success(_pointer(PARTY[1]))
        reader.payloads[(PARTY[1] + 0x168, 8)] = _pointer(TARGET_COMPONENTS[1])
        reader.payloads[(TARGET_COMPONENTS[1] + 0x170, 8)] = _pointer(TARGETS[1])
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.UNAVAILABLE)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED,
            )
            self.assertIn("changed", result.reason)
        finally:
            session.close()

    def test_changed_active_party_member_between_samples_is_unavailable(self) -> None:
        replacement = 0x2000E000
        reader = self._reader(slot=1)
        reader.overrides[(CONTROLLER + 0x138, 2)] = _success(_pointer(replacement))
        reader.overrides[(CONTROLLER + 0x140, 2)] = _success(_pointer(replacement))
        reader.overrides[(CONTROLLER + 0x150, 2)] = _success(_pointer(replacement))
        reader.payloads[(replacement + 0x168, 8)] = _pointer(TARGET_COMPONENTS[1])
        reader.payloads[(TARGET_COMPONENTS[1] + 0x170, 8)] = _pointer(TARGETS[0])
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.UNAVAILABLE)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED,
            )
            self.assertIn("changed", result.reason)
        finally:
            session.close()

    def test_changed_active_raw_evidence_is_classified_before_target_evidence(self) -> None:
        replacement = 0x2000E000
        reader = self._reader(slot=1)
        reader.overrides[(CONTROLLER + 0x158, 2)] = _success(_pointer(replacement))
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.UNAVAILABLE)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED,
            )
        finally:
            session.close()

    def test_changed_targeting_component_is_unavailable(self) -> None:
        reader = self._reader()
        reader.overrides[(PARTY[0] + 0x168, 2)] = _success(
            _pointer(TARGET_COMPONENTS[1])
        )
        reader.payloads[(TARGET_COMPONENTS[1] + 0x170, 8)] = _pointer(TARGETS[0])
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.UNAVAILABLE)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
            )
        finally:
            session.close()

    def test_changed_non_null_target_is_unavailable(self) -> None:
        reader = self._reader()
        reader.overrides[(TARGET_COMPONENTS[0] + 0x170, 2)] = _success(
            _pointer(TARGETS[1])
        )
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.UNAVAILABLE)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
            )
        finally:
            session.close()

    def test_changed_target_presence_is_unavailable(self) -> None:
        reader = self._reader()
        reader.overrides[(TARGET_COMPONENTS[0] + 0x170, 2)] = _success(_pointer(0))
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.UNAVAILABLE)
            self.assertIsNone(result.target_present)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
            )
        finally:
            session.close()

    def test_partial_and_failed_target_reads_are_typed(self) -> None:
        cases = (
            (
                MemoryReadResult(
                    MemoryReadState.ERROR,
                    MemoryReadReason.PARTIAL_READ,
                    "Leaky partial detail.",
                    b"\x00",
                ),
                TargetLockObservationState.UNAVAILABLE,
                TargetLockObservationReason.PARTIAL_READ,
            ),
            (
                MemoryReadResult(
                    MemoryReadState.ERROR,
                    MemoryReadReason.BACKEND_FAILURE,
                    "Leaky backend detail 0xDEADBEEF.",
                ),
                TargetLockObservationState.ERROR,
                TargetLockObservationReason.BACKEND_ERROR,
            ),
        )
        for failure, expected, expected_reason in cases:
            with self.subTest(expected=expected, expected_reason=expected_reason):
                reader = self._reader()
                reader.overrides[(PARTY[0] + 0x168, 1)] = failure
                result, session, _ = self._observe(reader)
                try:
                    self.assertEqual(result.status, expected)
                    self.assertIs(result.reason_code, expected_reason)
                    self.assertNotIn("DEADBEEF", result.reason)
                    self.assertNotIn("0x", result.reason)
                finally:
                    session.close()

    def test_closed_and_unvalidated_sessions_refuse_without_reader_use(self) -> None:
        for accepted, close_first, expected_reason in (
            (
                False,
                False,
                TargetLockObservationReason.BUILD_OR_PROFILE_REFUSED,
            ),
            (True, True, TargetLockObservationReason.PREREQUISITE_REFUSED),
        ):
            with self.subTest(accepted=accepted, close_first=close_first):
                session, backend = self._session(accepted=accepted)
                if close_first:
                    session.close()
                factory_calls: list[object] = []
                result = observe_target_lock(
                    session,
                    self._verified(),
                    self._active_profile(),
                    self._target_profile(),
                    lambda value: factory_calls.append(value),
                )
                self.assertEqual(result.status, TargetLockObservationState.REFUSED)
                self.assertIs(result.reason_code, expected_reason)
                self.assertEqual(factory_calls, [])
                session.close()
                self.assertEqual(backend.closed_handles, [backend.handle])

    def test_inherited_active_slot_pawn_and_index_refusals_fail_closed(self) -> None:
        readers = []
        null_pawn = self._reader()
        null_pawn.payloads[(CONTROLLER + 0x138, 8)] = _pointer(0)
        readers.append((
            null_pawn,
            TargetLockObservationReason.POINTER_OR_COMPONENT_UNAVAILABLE,
        ))
        pawn_disagreement = self._reader(pawn=PARTY[0], acknowledged_pawn=PARTY[1])
        readers.append((
            pawn_disagreement,
            TargetLockObservationReason.OBSERVATION_UNAVAILABLE,
        ))
        index_disagreement = self._reader(slot=1)
        index_disagreement.payloads[(CONTROLLER + 0x148, 1)] = bytes((2,))
        readers.append((
            index_disagreement,
            TargetLockObservationReason.OBSERVATION_UNAVAILABLE,
        ))
        for reader, expected_reason in readers:
            with self.subTest(reader=reader, expected_reason=expected_reason):
                result, session, _ = self._observe(reader)
                try:
                    self.assertEqual(
                        result.status, TargetLockObservationState.UNAVAILABLE
                    )
                    self.assertIs(result.reason_code, expected_reason)
                    self.assertFalse(
                        any(
                            address == PARTY[0] + 0x168
                            for address, _ in reader.read_calls
                        )
                    )
                finally:
                    session.close()

    def test_active_partial_read_is_classified_without_target_reads(self) -> None:
        reader = self._reader()
        reader.overrides[(WORLD + 0x120, 1)] = MemoryReadResult(
            MemoryReadState.ERROR,
            MemoryReadReason.PARTIAL_READ,
            "Private partial detail 0xDEADBEEF.",
            b"\x00",
        )
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.UNAVAILABLE)
            self.assertIs(
                result.reason_code, TargetLockObservationReason.PARTIAL_READ
            )
            self.assertFalse(
                any(address == PARTY[0] + 0x168 for address, _ in reader.read_calls)
            )
            self.assertNotIn("0x", result.reason)
        finally:
            session.close()

    def test_incomplete_second_samples_are_never_classified_as_changed(self) -> None:
        for address in (WORLD + 0x120, TARGET_COMPONENTS[0] + 0x170):
            with self.subTest(address=address):
                reader = self._reader()
                reader.overrides[(address, 2)] = MemoryReadResult(
                    MemoryReadState.ERROR,
                    MemoryReadReason.PARTIAL_READ,
                    "Private second-sample detail 0xDEADBEEF.",
                    b"\x00",
                )
                result, session, _ = self._observe(reader)
                try:
                    self.assertEqual(
                        result.status, TargetLockObservationState.UNAVAILABLE
                    )
                    self.assertIs(
                        result.reason_code,
                        TargetLockObservationReason.PARTIAL_READ,
                    )
                    self.assertNotIn(
                        result.reason_code,
                        {
                            TargetLockObservationReason.ACTIVE_PREREQUISITE_CHANGED,
                            TargetLockObservationReason.TARGET_EVIDENCE_CHANGED,
                        },
                    )
                    self.assertNotIn("0x", result.reason)
                finally:
                    session.close()

    def test_active_backend_failure_remains_distinct_and_sanitized(self) -> None:
        reader = self._reader()
        reader.overrides[(WORLD + 0x120, 1)] = MemoryReadResult(
            MemoryReadState.ERROR,
            MemoryReadReason.BACKEND_FAILURE,
            "Private active backend detail 0xDEADBEEF.",
        )
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.ERROR)
            self.assertIs(
                result.reason_code, TargetLockObservationReason.BACKEND_ERROR
            )
            self.assertNotIn("0x", result.reason)
            self.assertNotIn("DEADBEEF", result.reason)
        finally:
            session.close()

    def test_active_and_target_reader_refusals_are_distinct(self) -> None:
        for address in (WORLD + 0x120, PARTY[0] + 0x168):
            with self.subTest(address=address):
                reader = self._reader()
                reader.overrides[(address, 1)] = MemoryReadResult(
                    MemoryReadState.REFUSED,
                    MemoryReadReason.BUILD_NOT_VALIDATED,
                    "Private refusal detail 0xDEADBEEF.",
                )
                result, session, _ = self._observe(reader)
                try:
                    self.assertEqual(
                        result.status, TargetLockObservationState.REFUSED
                    )
                    self.assertIs(
                        result.reason_code,
                        TargetLockObservationReason.READER_REFUSED,
                    )
                    self.assertNotIn("0x", result.reason)
                finally:
                    session.close()

    def test_unverified_read_path_is_prerequisite_refusal(self) -> None:
        session, backend = self._session()
        factory_calls: list[object] = []
        try:
            result = observe_target_lock(
                session,
                ReadPathVerificationResult.not_requested(),
                self._active_profile(),
                self._target_profile(),
                lambda value: factory_calls.append(value),
            )
            self.assertEqual(result.status, TargetLockObservationState.REFUSED)
            self.assertIs(
                result.reason_code,
                TargetLockObservationReason.PREREQUISITE_REFUSED,
            )
            self.assertEqual(factory_calls, [])
        finally:
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_unexpected_factory_exception_is_sanitized(self) -> None:
        session, backend = self._session()

        def fail_factory(_: BuildValidationSession) -> SyntheticMemoryReader:
            raise RuntimeError("Private factory failure 0xDEADBEEF")

        try:
            result = observe_target_lock(
                session,
                self._verified(),
                self._active_profile(),
                self._target_profile(),
                fail_factory,
            )
            self.assertEqual(result.status, TargetLockObservationState.ERROR)
            self.assertIs(
                result.reason_code, TargetLockObservationReason.UNEXPECTED_ERROR
            )
            self.assertNotIn("0x", result.reason)
            self.assertNotIn("DEADBEEF", result.reason)
        finally:
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_inactive_stale_targets_are_ignored_and_never_read(self) -> None:
        reader = self._reader(slot=1, target=0)
        for member, component, target in zip(
            PARTY[1:], TARGET_COMPONENTS[1:], TARGETS[1:]
        ):
            reader.payloads[(member + 0x168, 8)] = _pointer(component)
            reader.payloads[(component + 0x170, 8)] = _pointer(target)
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, TargetLockObservationState.OBSERVED)
            self.assertIs(result.target_present, False)
            read_addresses = {address for address, _ in reader.read_calls}
            self.assertNotIn(PARTY[1] + 0x168, read_addresses)
            self.assertNotIn(PARTY[2] + 0x168, read_addresses)
            self.assertNotIn(TARGET_COMPONENTS[1] + 0x170, read_addresses)
            self.assertNotIn(TARGET_COMPONENTS[2] + 0x170, read_addresses)
        finally:
            session.close()

    def test_default_and_active_slot_only_modes_perform_no_target_reads(self) -> None:
        factory_calls: list[object] = []
        engine = build_engine(reader_factory=lambda value: factory_calls.append(value))
        try:
            self.assertEqual(factory_calls, [])
            self.assertEqual(
                engine.snapshot().memory.target_lock_observation.status,
                TargetLockObservationState.NOT_REQUESTED,
            )
        finally:
            engine.shutdown()

        reader = self._reader(slot=1)
        target_addresses = {PARTY[0] + 0x168, TARGET_COMPONENTS[0] + 0x170}
        # Use a separately owned session to prove the existing 3C transaction
        # does not traverse either target field.
        active_session, active_backend = self._session()
        try:
            active_result = observe_active_slot(
                active_session,
                self._verified(),
                self._active_profile(),
                lambda _: reader,
            )
            self.assertEqual(
                active_result.status, ActiveSlotObservationState.CONFIRMED
            )
            self.assertTrue(
                target_addresses.isdisjoint(address for address, _ in reader.read_calls)
            )
        finally:
            active_session.close()
        self.assertEqual(active_backend.closed_handles, [active_backend.handle])

    def test_cli_target_observation_requires_all_explicit_gates(self) -> None:
        args = parse_args([
            "--build-profile", "build.json",
            "--verify-read-path",
            "--observation-profile", "profiles/user/active.json",
            "--target-observation-profile", "profiles/user/target.json",
            "--observe-target-lock",
        ])
        self.assertTrue(args.observe_target_lock)
        invalid = (
            ["--observe-target-lock"],
            ["--build-profile", "build.json", "--observe-target-lock"],
            [
                "--build-profile", "build.json", "--verify-read-path",
                "--observe-target-lock",
            ],
            [
                "--build-profile", "build.json", "--verify-read-path",
                "--observation-profile", "active.json", "--observe-target-lock",
            ],
            ["--target-observation-profile", "target.json"],
        )
        for command in invalid:
            with self.subTest(command=command):
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        parse_args(command)

    def test_result_ui_and_safety_event_do_not_expose_private_values(self) -> None:
        application = QApplication.instance() or QApplication([])
        reader = self._reader()
        result, session, backend = self._observe(reader)
        self.assertEqual(
            [field.name for field in fields(result)],
            ["status", "target_present", "evidence", "reason", "reason_code"],
        )
        engine = CombatEngine(
            BuildValidationMemoryService(
                session,
                self._verified(),
                target_lock_observation=result,
            ),
            DisabledInputService(),
        )
        window = MainWindow(engine)
        try:
            window.show()
            application.processEvents()
            snapshot = engine.snapshot()
            combined = " ".join((
                result.evidence,
                result.reason,
                window._target_lock_value.text(),
                snapshot.last_event,
            ))
            self.assertIn(
                "Observed — stable target present", window._target_lock_value.text()
            )
            self.assertEqual(
                window._target_lock_value.text(),
                "Observed — stable target present. Two complete samples agreed on "
                "one stable non-null target. This diagnostic does not identify or "
                "classify the target.",
            )
            self.assertNotIn(result.reason_code.value, window._target_lock_value.text())
            self.assertFalse(snapshot.memory.state_available)
            self.assertFalse(snapshot.input_available)
            self.assertNotIn("0x", combined)
            for value in (*PARTY, *TARGET_COMPONENTS, *TARGETS):
                self.assertNotIn(str(value), combined)
        finally:
            window.close()
            application.processEvents()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_target_lock_ui_explains_internal_active_party_resolution(self) -> None:
        application = QApplication.instance() or QApplication([])
        result, session, backend = self._observe(self._reader())
        engine = CombatEngine(
            BuildValidationMemoryService(
                session,
                self._verified(),
                target_lock_observation=result,
            ),
            DisabledInputService(),
        )
        window = MainWindow(engine)
        try:
            window.show()
            application.processEvents()
            snapshot = engine.snapshot()
            self.assertEqual(
                snapshot.memory.active_slot_observation.status,
                ActiveSlotObservationState.NOT_REQUESTED,
            )
            self.assertEqual(
                snapshot.memory.target_lock_observation.status,
                TargetLockObservationState.OBSERVED,
            )
            active_slot_text = window._active_slot_value.text()
            self.assertEqual(
                active_slot_text,
                "Not separately requested or exposed. The complete active-party "
                "resolver was used internally for the target-lock diagnostic.",
            )
            self.assertNotIn("Slot", active_slot_text)
            self.assertNotIn("0x", active_slot_text)
            for value in (*PARTY, *TARGET_COMPONENTS, *TARGETS):
                self.assertNotIn(str(value), active_slot_text)
        finally:
            window.close()
            application.processEvents()
        self.assertEqual(backend.closed_handles, [backend.handle])


if __name__ == "__main__":
    unittest.main()
