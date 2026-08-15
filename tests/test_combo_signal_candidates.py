from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import fields
import copy
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import parse_args
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.active_slot import ActiveSlotObservationProfile
from dragonsword_accessibility.memory.build_validation import (
    BuildValidationResult,
    BuildValidationSession,
    ExecutableIdentity,
    ValidationReason,
)
from dragonsword_accessibility.memory.combo_component import ComboVerifierProfile
from dragonsword_accessibility.memory.combo_signal_candidates import (
    ComboSignalCandidateProfile,
    ComboSignalCandidateProfileFormatError,
    ComboSignalProfileErrorReason,
    observe_combo_signal_candidates,
)
from dragonsword_accessibility.memory.process import OwnedReadOnlyProcess
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationReason,
    ReadPathVerificationResult,
    verify_read_path,
)
from dragonsword_accessibility.memory.reader import (
    MemoryReadReason,
    MemoryReadResult,
    MemoryReadState,
)
from dragonsword_accessibility.models import (
    BuildValidationState,
    ComboSampleStability,
    ComboSignalCandidateReason,
    ComboSignalCandidateResult,
    ComboSignalCandidateStatus,
    ReadPathVerificationState,
)
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.ui.main_window import MainWindow


MODULE_BASE = 0x10000000
DIGEST = "ab" * 32
WORLD = 0x20000000
GAME_INSTANCE = 0x20001000
LOCAL_PLAYERS_DATA = 0x20002000
LOCAL_PLAYER = 0x20003000
CONTROLLER = 0x20004000
PARTY = (0x20005000, 0x20006000, 0x20007000)
COMPONENT = 0x21000000
CLASS = 0x22000000
POOL = MODULE_BASE + 0x200
NAME_BLOCK = 0x23000000
CURRENT_BLOCK_POINTER = 0x24000000
EXPECTED = b"DsPCComboComponent"
CANDIDATE_OFFSET = 0x180


def _pointer(value: int) -> bytes:
    return value.to_bytes(8, "little", signed=False)


def _signed_pair(first: int, second: int) -> bytes:
    return first.to_bytes(1, "little", signed=True) + second.to_bytes(
        1, "little", signed=True
    )


def _success(data: bytes) -> MemoryReadResult:
    return MemoryReadResult(
        MemoryReadState.SUCCESS,
        MemoryReadReason.EXACT_READ,
        "synthetic exact read",
        data,
    )


class SyntheticBackend:
    def __init__(self) -> None:
        self.handle = object()

    def read_process_memory(self, *_: object) -> bytes:
        raise AssertionError("Candidate tests must use the injected reader")

    def close_handle(self, _: object) -> None:
        pass


class SyntheticReader:
    def __init__(self, payloads: dict[tuple[int, int], bytes]) -> None:
        self.payloads = payloads
        self.calls: list[tuple[int, int]] = []
        self.overrides: dict[tuple[int, int, int], MemoryReadResult] = {}
        self.raise_at: int | None = None
        self._counts: dict[tuple[int, int], int] = {}

    def read(self, address: int, length: int) -> MemoryReadResult:
        self.calls.append((address, length))
        if self.raise_at == len(self.calls):
            raise OSError("private native exception at 0xDEADBEEF")
        key = (address, length)
        occurrence = self._counts.get(key, 0) + 1
        self._counts[key] = occurrence
        override = self.overrides.get((address, length, occurrence))
        if override is not None:
            return override
        data = self.payloads.get(key)
        if data is None:
            return MemoryReadResult(
                MemoryReadState.ERROR,
                MemoryReadReason.BACKEND_FAILURE,
                "private missing address 0xDEADBEEF",
            )
        return _success(data)


class ComboSignalCandidateTests(unittest.TestCase):
    def _active_raw(self) -> dict[str, object]:
        return {
            "format_version": 1,
            "build_executable_sha256": DIGEST,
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
        }

    def _combo_raw(self) -> dict[str, object]:
        return {
            "format_version": 1,
            "label": "Synthetic exact-build combo candidate",
            "build_executable_sha256": DIGEST,
            "combo_component_offset": "0x178",
            "expected_class_name": EXPECTED.decode("ascii"),
            "uobject": {
                "class_private_offset": "0x10",
                "name_private_offset": "0x18",
                "outer_private_offset": "0x20",
            },
            "fname": {
                "size": "0x8",
                "comparison_index_offset": "0x0",
                "number_offset": "0x4",
            },
            "pool": {
                "gnames_rva": "0x200",
                "current_block_offset": "0x8",
                "current_byte_cursor_offset": "0xC",
                "blocks_offset": "0x10",
                "block_offset_bits": 16,
            },
            "entry": {
                "stride": 2,
                "header_offset": 0,
                "length_shift": 6,
                "length_mask": "0x3FF",
                "wide_mask": "0x1",
                "payload_gap": 0,
            },
        }

    def _signal_raw(self) -> dict[str, object]:
        return {
            "format_version": 1,
            "label": "Synthetic adjacent uninterpreted candidates",
            "build_executable_sha256": DIGEST,
            "candidate_a_offset": "0x180",
            "candidate_b_offset": "0x181",
        }

    def _session(
        self,
        *,
        digest: str = DIGEST,
        accepted: bool = True,
    ) -> BuildValidationSession:
        backend = SyntheticBackend()
        process = OwnedReadOnlyProcess(backend, 4242, backend.handle)
        result = BuildValidationResult(
            BuildValidationState.VALIDATED if accepted else BuildValidationState.REFUSED,
            ValidationReason.EXACT_MATCH if accepted else ValidationReason.WRONG_HASH,
            "Synthetic result.",
            "Synthetic build",
            ExecutableIdentity(
                process_id=4242,
                process_name="Synthetic.exe",
                module_name="Synthetic.exe",
                path=Path("Synthetic.exe"),
                module_base=MODULE_BASE,
            ),
            digest,
        )
        return BuildValidationSession(result, process)

    def _verified(self) -> ReadPathVerificationResult:
        return ReadPathVerificationResult(
            ReadPathVerificationState.VERIFIED,
            ReadPathVerificationReason.PE_SIGNATURE_MATCH,
            "Synthetic verified path.",
        )

    def _reader(
        self,
        *,
        slot: int = 1,
        candidate_a: int = -1,
        candidate_b: int = 1,
        component: int = COMPONENT,
        class_pointer: int = CLASS,
        owner: int | None = None,
    ) -> SyntheticReader:
        active = PARTY[slot - 1]
        owner_value = active if owner is None else owner
        comparison_index = 0x10003
        current_block = 2
        current_cursor = 0x100
        name_block = comparison_index >> 16
        entry_offset = (comparison_index & 0xFFFF) * 2
        payloads = {
            (MODULE_BASE + 0x100, 8): _pointer(WORLD),
            (WORLD + 0x120, 8): _pointer(GAME_INSTANCE),
            (GAME_INSTANCE + 0x128, 12): _pointer(LOCAL_PLAYERS_DATA)
            + (1).to_bytes(4, "little", signed=True),
            (LOCAL_PLAYERS_DATA, 8): _pointer(LOCAL_PLAYER),
            (LOCAL_PLAYER + 0x130, 8): _pointer(CONTROLLER),
            (CONTROLLER + 0x148, 1): bytes((slot - 1,)),
            (CONTROLLER + 0x138, 8): _pointer(active),
            (CONTROLLER + 0x140, 8): _pointer(active),
            (CONTROLLER + 0x150, 8): _pointer(PARTY[0]),
            (CONTROLLER + 0x158, 8): _pointer(PARTY[1]),
            (CONTROLLER + 0x160, 8): _pointer(PARTY[2]),
            (active + 0x178, 8): _pointer(component),
            (component + 0x10, 24): _pointer(class_pointer)
            + b"\x00" * 8
            + _pointer(owner_value),
            (class_pointer + 0x18, 8): comparison_index.to_bytes(4, "little")
            + b"\x00" * 4,
            (POOL + 0x8, 8): current_block.to_bytes(4, "little")
            + current_cursor.to_bytes(4, "little"),
            (POOL + 0x10 + current_block * 8, 16): _pointer(
                CURRENT_BLOCK_POINTER
            )
            + _pointer(0),
            (POOL + 0x10 + name_block * 8, 8): _pointer(NAME_BLOCK),
            (NAME_BLOCK + entry_offset, 2): (len(EXPECTED) << 6).to_bytes(
                2, "little"
            ),
            (NAME_BLOCK + entry_offset + 2, len(EXPECTED)): EXPECTED,
            (component + CANDIDATE_OFFSET, 2): _signed_pair(
                candidate_a, candidate_b
            ),
        }
        return SyntheticReader(payloads)

    def _observe(
        self,
        reader: SyntheticReader,
        *,
        session: BuildValidationSession | None = None,
        signal_profile: ComboSignalCandidateProfile | None = None,
    ) -> tuple[ComboSignalCandidateResult, BuildValidationSession]:
        owned = session or self._session()
        result = observe_combo_signal_candidates(
            owned,
            self._verified(),
            ActiveSlotObservationProfile.parse(self._active_raw()),
            ComboVerifierProfile.parse(self._combo_raw()),
            signal_profile or ComboSignalCandidateProfile.parse(self._signal_raw()),
            lambda _: reader,
        )
        return result, owned

    def test_result_has_only_sanitized_required_fields(self) -> None:
        self.assertEqual(
            [field.name for field in fields(ComboSignalCandidateResult)],
            ["status", "reason", "sample_stability", "candidate_a", "candidate_b"],
        )

    def test_profile_is_strict_and_rejects_unknown_missing_wrong_and_sha_fields(self) -> None:
        cases: list[tuple[ComboSignalProfileErrorReason, dict[str, object]]] = []
        unknown = self._signal_raw(); unknown["cooldown_offset"] = "0x182"
        cases.append((ComboSignalProfileErrorReason.UNKNOWN_FIELD, unknown))
        missing = self._signal_raw(); del missing["candidate_b_offset"]
        cases.append((ComboSignalProfileErrorReason.MISSING_FIELD, missing))
        wrong_type = self._signal_raw(); wrong_type["candidate_a_offset"] = 0x180
        cases.append((ComboSignalProfileErrorReason.MALFORMED, wrong_type))
        bad_sha = self._signal_raw(); bad_sha["build_executable_sha256"] = "not-a-sha"
        cases.append((ComboSignalProfileErrorReason.MALFORMED, bad_sha))
        not_adjacent = self._signal_raw(); not_adjacent["candidate_b_offset"] = "0x182"
        cases.append((ComboSignalProfileErrorReason.CROSS_FIELD_INVALID, not_adjacent))
        unsupported = self._signal_raw(); unsupported["format_version"] = 2
        cases.append((ComboSignalProfileErrorReason.UNSUPPORTED_VERSION, unsupported))
        for expected, raw in cases:
            with self.subTest(expected=expected), self.assertRaises(
                ComboSignalCandidateProfileFormatError
            ) as raised:
                ComboSignalCandidateProfile.parse(raw)
            self.assertEqual(raised.exception.reason, expected)

    def test_profile_load_rejects_duplicate_and_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            duplicate = root / "duplicate.json"
            duplicate.write_text(
                '{"format_version":1,"format_version":1}', encoding="utf-8"
            )
            with self.assertRaises(ComboSignalCandidateProfileFormatError) as raised:
                ComboSignalCandidateProfile.load(duplicate)
            self.assertEqual(
                raised.exception.reason,
                ComboSignalProfileErrorReason.DUPLICATE_FIELD,
            )
            with self.assertRaises(ComboSignalCandidateProfileFormatError) as raised:
                ComboSignalCandidateProfile.load(root / "missing.json")
            self.assertEqual(
                raised.exception.reason,
                ComboSignalProfileErrorReason.UNAVAILABLE,
            )

    def test_all_active_slots_and_signed_boundary_values_are_stable(self) -> None:
        pairs = ((-128, -1), (0, 1), (127, -128))
        for slot, pair in zip((1, 2, 3), pairs, strict=True):
            with self.subTest(slot=slot, pair=pair):
                reader = self._reader(
                    slot=slot, candidate_a=pair[0], candidate_b=pair[1]
                )
                result, session = self._observe(reader)
                try:
                    self.assertEqual(result.status, ComboSignalCandidateStatus.OBSERVED)
                    self.assertEqual(result.sample_stability, ComboSampleStability.STABLE)
                    self.assertEqual((result.candidate_a, result.candidate_b), pair)
                    self.assertEqual(len(reader.calls), 40)
                finally:
                    session.close()

    def test_each_candidate_change_shape_fails_closed(self) -> None:
        for second_a, second_b in ((2, 1), (-1, 2), (2, 2)):
            reader = self._reader(candidate_a=-1, candidate_b=1)
            reader.overrides[(COMPONENT + CANDIDATE_OFFSET, 2, 2)] = _success(
                _signed_pair(second_a, second_b)
            )
            result, session = self._observe(reader)
            try:
                self.assertEqual(result.status, ComboSignalCandidateStatus.UNAVAILABLE)
                self.assertEqual(result.reason, ComboSignalCandidateReason.CANDIDATES_CHANGED)
                self.assertEqual(result.sample_stability, ComboSampleStability.CHANGED)
                self.assertIsNone(result.candidate_a)
                self.assertIsNone(result.candidate_b)
            finally:
                session.close()

    def test_active_member_component_class_and_ownership_changes_fail_closed(self) -> None:
        mutations = []

        def active_change(reader: SyntheticReader) -> None:
            reader.overrides[(CONTROLLER + 0x148, 1, 2)] = _success(b"\x01")
            reader.overrides[(CONTROLLER + 0x138, 8, 2)] = _success(_pointer(PARTY[1]))
            reader.overrides[(CONTROLLER + 0x140, 8, 2)] = _success(_pointer(PARTY[1]))
            reader.payloads[(PARTY[1] + 0x178, 8)] = _pointer(COMPONENT)

        mutations.append(active_change)

        def component_change(reader: SyntheticReader) -> None:
            second = 0x21001000
            reader.overrides[(PARTY[0] + 0x178, 8, 2)] = _success(_pointer(second))
            reader.payloads[(second + 0x10, 24)] = (
                _pointer(CLASS) + b"\x00" * 8 + _pointer(PARTY[0])
            )
            reader.payloads[(second + CANDIDATE_OFFSET, 2)] = _signed_pair(-1, 1)

        mutations.append(component_change)

        def class_change(reader: SyntheticReader) -> None:
            second = 0x22001000
            reader.overrides[(COMPONENT + 0x10, 24, 2)] = _success(
                _pointer(second) + b"\x00" * 8 + _pointer(PARTY[0])
            )
            reader.payloads[(second + 0x18, 8)] = (0x10003).to_bytes(
                4, "little"
            ) + b"\x00" * 4

        mutations.append(class_change)
        mutations.append(
            lambda reader: reader.overrides.__setitem__(
                (COMPONENT + 0x10, 24, 2),
                _success(_pointer(CLASS) + b"\x00" * 8 + _pointer(0x20008000)),
            )
        )
        for mutate in mutations:
            reader = self._reader()
            mutate(reader)
            result, session = self._observe(reader)
            try:
                self.assertNotEqual(result.status, ComboSignalCandidateStatus.OBSERVED)
                self.assertIsNone(result.candidate_a)
                self.assertIsNone(result.candidate_b)
            finally:
                session.close()

    def test_partial_candidate_read_in_either_sample_is_sanitized(self) -> None:
        for occurrence in (1, 2):
            reader = self._reader()
            reader.overrides[(COMPONENT + CANDIDATE_OFFSET, 2, occurrence)] = (
                MemoryReadResult(
                    MemoryReadState.ERROR,
                    MemoryReadReason.PARTIAL_READ,
                    "private partial 0xDEADBEEF",
                )
            )
            result, session = self._observe(reader)
            try:
                self.assertEqual(result.status, ComboSignalCandidateStatus.UNAVAILABLE)
                self.assertEqual(
                    result.reason,
                    ComboSignalCandidateReason.CANDIDATE_READ_INCOMPLETE,
                )
                self.assertIsNone(result.candidate_a)
                self.assertIsNone(result.candidate_b)
            finally:
                session.close()

    def test_backend_and_unexpected_exceptions_are_sanitized(self) -> None:
        backend = self._reader()
        backend.overrides[(COMPONENT + CANDIDATE_OFFSET, 2, 1)] = MemoryReadResult(
            MemoryReadState.ERROR,
            MemoryReadReason.BACKEND_FAILURE,
            "private handle 0xDEADBEEF",
        )
        result, session = self._observe(backend)
        try:
            self.assertEqual(result.status, ComboSignalCandidateStatus.ERROR)
            self.assertEqual(result.reason, ComboSignalCandidateReason.BACKEND_FAILURE)
            self.assertNotIn("DEADBEEF", result.reason.value)
        finally:
            session.close()

        exploding = self._reader(); exploding.raise_at = 20
        result, session = self._observe(exploding)
        try:
            self.assertEqual(result.status, ComboSignalCandidateStatus.ERROR)
            self.assertEqual(result.reason, ComboSignalCandidateReason.UNEXPECTED_FAILURE)
        finally:
            session.close()

    def test_prerequisites_and_failed_component_proof_read_zero_candidates(self) -> None:
        mismatched = copy.deepcopy(self._signal_raw())
        mismatched["build_executable_sha256"] = "1" * 64
        factory_called = False

        def factory(_: BuildValidationSession) -> SyntheticReader:
            nonlocal factory_called
            factory_called = True
            return self._reader()

        session = self._session()
        try:
            result = observe_combo_signal_candidates(
                session,
                self._verified(),
                ActiveSlotObservationProfile.parse(self._active_raw()),
                ComboVerifierProfile.parse(self._combo_raw()),
                ComboSignalCandidateProfile.parse(mismatched),
                factory,
            )
            self.assertEqual(result.reason, ComboSignalCandidateReason.SIGNAL_PROFILE_MISMATCH)
            self.assertFalse(factory_called)
        finally:
            session.close()

        wrong_owner = self._reader(owner=0x20008000)
        result, session = self._observe(wrong_owner)
        try:
            candidate_reads = [
                call
                for call in wrong_owner.calls
                if call == (COMPONENT + CANDIDATE_OFFSET, 2)
            ]
            self.assertEqual(candidate_reads, [])
            self.assertEqual(result.reason, ComboSignalCandidateReason.COMPONENT_PROOF_FAILED)
        finally:
            session.close()

    def test_exact_40_read_transaction_and_41_call_complete_invocation(self) -> None:
        reader = self._reader()
        result, session = self._observe(reader)
        try:
            self.assertEqual(result.status, ComboSignalCandidateStatus.OBSERVED)
            self.assertEqual(len(reader.calls), 40)
            self.assertEqual(reader.calls[19], (COMPONENT + CANDIDATE_OFFSET, 2))
            self.assertEqual(reader.calls[39], (COMPONENT + CANDIDATE_OFFSET, 2))
        finally:
            session.close()

    def test_candidate_address_overflow_and_read_ceiling_fail_closed(self) -> None:
        near_limit_component = 0x00007FFFFFFFFF00
        overflowing = self._reader(component=near_limit_component)
        result, session = self._observe(overflowing)
        try:
            self.assertEqual(result.status, ComboSignalCandidateStatus.REFUSED)
            self.assertEqual(result.reason, ComboSignalCandidateReason.ARITHMETIC_INVALID)
            self.assertIsNone(result.candidate_a)
            self.assertIsNone(result.candidate_b)
        finally:
            session.close()

        reader = self._reader()
        from dragonsword_accessibility.memory import combo_signal_candidates as module

        original_read_sample = module._read_sample

        def consume_twentieth_proof_read(*args: object) -> object:
            proof = original_read_sample(*args)
            budgeted_reader = args[0]
            assert hasattr(budgeted_reader, "read")
            budgeted_reader.read(MODULE_BASE + 0x100, 8)
            return proof

        session = self._session()
        try:
            with patch.object(module, "_read_sample", consume_twentieth_proof_read):
                result = observe_combo_signal_candidates(
                    session,
                    self._verified(),
                    ActiveSlotObservationProfile.parse(self._active_raw()),
                    ComboVerifierProfile.parse(self._combo_raw()),
                    ComboSignalCandidateProfile.parse(self._signal_raw()),
                    lambda _: reader,
                )
            self.assertEqual(result.status, ComboSignalCandidateStatus.REFUSED)
            self.assertEqual(result.reason, ComboSignalCandidateReason.READ_CEILING)
            self.assertEqual(len(reader.calls), 20)
            self.assertNotIn((COMPONENT + CANDIDATE_OFFSET, 2), reader.calls)
        finally:
            session.close()

        reader = self._reader()
        reader.payloads[(MODULE_BASE, 2)] = b"MZ"
        session = self._session()
        try:
            verification = verify_read_path(session, lambda _: reader)
            result = observe_combo_signal_candidates(
                session,
                verification,
                ActiveSlotObservationProfile.parse(self._active_raw()),
                ComboVerifierProfile.parse(self._combo_raw()),
                ComboSignalCandidateProfile.parse(self._signal_raw()),
                lambda _: reader,
            )
            self.assertEqual(verification.state, ReadPathVerificationState.VERIFIED)
            self.assertEqual(result.status, ComboSignalCandidateStatus.OBSERVED)
            self.assertEqual(reader.calls[0], (MODULE_BASE, 2))
            self.assertEqual(len(reader.calls), 41)
        finally:
            session.close()

    def test_only_active_component_and_exact_candidate_pair_are_accessed(self) -> None:
        reader = self._reader(slot=2)
        result, session = self._observe(reader)
        try:
            self.assertEqual(result.status, ComboSignalCandidateStatus.OBSERVED)
            component_offsets = {member + 0x178 for member in PARTY}
            component_reads = [call for call in reader.calls if call[0] in component_offsets]
            self.assertEqual(
                component_reads,
                [(PARTY[1] + 0x178, 8), (PARTY[1] + 0x178, 8)],
            )
            self.assertEqual(
                [call for call in reader.calls if call[0] == COMPONENT + CANDIDATE_OFFSET],
                [(COMPONENT + CANDIDATE_OFFSET, 2)] * 2,
            )
            prohibited = (
                "read_target", "read_cooldown", "read_combo_field", "send_input",
                "scan", "enumerate", "write", "fallback", "hook", "inject",
            )
            self.assertTrue(all(not hasattr(reader, name) for name in prohibited))
        finally:
            session.close()

    def test_ui_labels_values_uninterpreted_and_keeps_authoritative_state_off(self) -> None:
        application = QApplication.instance() or QApplication([])
        reader = self._reader(candidate_a=-128, candidate_b=127)
        result, session = self._observe(reader)
        engine = CombatEngine(
            BuildValidationMemoryService(
                session,
                self._verified(),
                combo_signal_candidates=result,
            ),
            DisabledInputService(),
        )
        window = MainWindow(engine)
        try:
            window.show(); application.processEvents()
            text = window._combo_signal_candidates_value.text()
            self.assertIn("Candidate A: -128", text)
            self.assertIn("Candidate B: 127", text)
            self.assertIn("uninterpreted candidates", text)
            self.assertIn("automation remain unavailable", text)
            self.assertFalse(engine.snapshot().memory.state_available)
            self.assertNotIn("0x", text)
            component_text = window._combo_component_value.text()
            self.assertIn("Confirmed internally", component_text)
            self.assertIn("no separate verifier result is exposed", component_text)
            self.assertNotIn("0x", component_text)
            self.assertIn(
                "authoritative signal and combat state remain unavailable",
                engine.snapshot().last_event,
            )
        finally:
            window.close(); application.processEvents()

    def test_cli_requires_every_profile_and_is_mutually_exclusive(self) -> None:
        required = [
            "--build-profile", "build.json",
            "--verify-read-path",
            "--observation-profile", "active.json",
            "--combo-verifier-profile", "combo.json",
            "--combo-signal-candidate-profile", "signals.json",
            "--observe-combo-signal-candidates",
        ]
        args = parse_args(required)
        self.assertTrue(args.observe_combo_signal_candidates)
        missing_shapes = (
            ["--observe-combo-signal-candidates"],
            required[2:],
        )
        for argv in missing_shapes:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(argv)
        for conflicting in (
            "--observe-active-slot",
            "--observe-target-lock",
            "--verify-active-combo-component",
        ):
            with self.subTest(conflicting=conflicting), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(required + [conflicting])


if __name__ == "__main__":
    unittest.main()
