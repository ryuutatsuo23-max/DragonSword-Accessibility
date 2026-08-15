from __future__ import annotations

from collections.abc import Callable
from dataclasses import fields
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr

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
from dragonsword_accessibility.memory.combo_component import (
    ComboProfileErrorReason,
    ComboVerifierProfile,
    ComboVerifierProfileFormatError,
    _BudgetedReader,
    _VerifierStopped,
    _checked_add,
    _checked_add_small,
    _checked_multiply,
    verify_active_combo_component,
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
    ComboClassRelation,
    ComboGeometryState,
    ComboOwnershipRelation,
    ComboSampleChange,
    ComboSampleStability,
    ComboVerifierReason,
    ComboVerifierResult,
    ComboVerifierStatus,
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


def _pointer(value: int) -> bytes:
    return value.to_bytes(8, "little", signed=False)


class SyntheticBackend:
    def __init__(self) -> None:
        self.handle = object()
        self.closed: list[object] = []

    def read_process_memory(self, *_: object) -> bytes:
        raise AssertionError("Verifier tests must use the injected reader")

    def close_handle(self, handle: object) -> None:
        self.closed.append(handle)


class SyntheticReader:
    def __init__(self, payloads: dict[tuple[int, int], bytes]) -> None:
        self.payloads = payloads
        self.calls: list[tuple[int, int]] = []
        self.overrides: dict[tuple[int, int, int], MemoryReadResult] = {}
        self.failure_at: int | None = None
        self.raise_at: int | None = None
        self._counts: dict[tuple[int, int], int] = {}

    def read(self, address: int, length: int) -> MemoryReadResult:
        self.calls.append((address, length))
        call_number = len(self.calls)
        if self.raise_at == call_number:
            raise OSError("private native failure 0xDEADBEEF")
        if self.failure_at == call_number:
            return MemoryReadResult(
                MemoryReadState.ERROR,
                MemoryReadReason.PARTIAL_READ,
                "private partial bytes 0xDEADBEEF",
                b"",
            )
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
                "private missing mapping 0xDEADBEEF",
            )
        return MemoryReadResult(
            MemoryReadState.SUCCESS,
            MemoryReadReason.EXACT_READ,
            "synthetic exact read",
            data,
        )


def _success(data: bytes) -> MemoryReadResult:
    return MemoryReadResult(
        MemoryReadState.SUCCESS,
        MemoryReadReason.EXACT_READ,
        "synthetic override",
        data,
    )


class ComboComponentVerifierTests(unittest.TestCase):
    def _active_raw(self, *, index_base: int = 0) -> dict[str, object]:
        return {
            "format_version": 1,
            "build_executable_sha256": DIGEST,
            "gworld_rva": "0x100",
            "current_pc_index_base": index_base,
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
            "label": "Synthetic build combo candidate",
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

    def _active_profile(self, *, index_base: int = 0) -> ActiveSlotObservationProfile:
        return ActiveSlotObservationProfile.parse(
            self._active_raw(index_base=index_base)
        )

    def _combo_profile(self) -> ComboVerifierProfile:
        return ComboVerifierProfile.parse(self._combo_raw())

    def _session(
        self,
        *,
        accepted: bool = True,
        digest: str = DIGEST,
        module_base: int | None = MODULE_BASE,
        closed: bool = False,
    ) -> tuple[BuildValidationSession, SyntheticBackend]:
        backend = SyntheticBackend()
        process = OwnedReadOnlyProcess(backend, 4242, backend.handle)
        result = BuildValidationResult(
            BuildValidationState.VALIDATED if accepted else BuildValidationState.REFUSED,
            ValidationReason.EXACT_MATCH if accepted else ValidationReason.WRONG_HASH,
            "Synthetic build result.",
            "Synthetic build",
            ExecutableIdentity(
                process_id=4242,
                process_name="Synthetic.exe",
                module_name="Synthetic.exe",
                path=Path("Synthetic.exe"),
                module_base=module_base,
            ),
            digest,
        )
        session = BuildValidationSession(result, process)
        if closed:
            session.close()
        return session, backend

    def _verified(self, value: bool = True) -> ReadPathVerificationResult:
        if not value:
            return ReadPathVerificationResult.not_requested()
        return ReadPathVerificationResult(
            ReadPathVerificationState.VERIFIED,
            ReadPathVerificationReason.PE_SIGNATURE_MATCH,
            "Synthetic read path verified.",
        )

    def _reader(
        self,
        *,
        slot: int = 1,
        index_base: int = 0,
        party: tuple[int, int, int] = PARTY,
        pawn: int | None = None,
        acknowledged: int | None = None,
        component: int = COMPONENT,
        owner: int | None = None,
        class_pointer: int = CLASS,
        comparison_index: int = 0x10003,
        number: int = 0,
        current_block: int = 2,
        current_cursor: int = 0x100,
        next_block: int = 0,
        current_block_pointer: int = CURRENT_BLOCK_POINTER,
        name_block_pointer: int = NAME_BLOCK,
        header: int | None = None,
        payload: bytes = EXPECTED,
    ) -> SyntheticReader:
        active = party[slot - 1]
        pawn_value = active if pawn is None else pawn
        acknowledged_value = active if acknowledged is None else acknowledged
        owner_value = active if owner is None else owner
        current_index = slot - 1 + index_base
        name_block = comparison_index >> 16
        entry_offset = (comparison_index & 0xFFFF) * 2
        selected_block = (
            current_block_pointer if name_block == current_block else name_block_pointer
        )
        header_value = (len(payload) << 6) if header is None else header
        payloads = {
            (MODULE_BASE + 0x100, 8): _pointer(WORLD),
            (WORLD + 0x120, 8): _pointer(GAME_INSTANCE),
            (GAME_INSTANCE + 0x128, 12): _pointer(LOCAL_PLAYERS_DATA) + (1).to_bytes(4, "little", signed=True),
            (LOCAL_PLAYERS_DATA, 8): _pointer(LOCAL_PLAYER),
            (LOCAL_PLAYER + 0x130, 8): _pointer(CONTROLLER),
            (CONTROLLER + 0x148, 1): bytes((current_index,)),
            (CONTROLLER + 0x138, 8): _pointer(pawn_value),
            (CONTROLLER + 0x140, 8): _pointer(acknowledged_value),
            (CONTROLLER + 0x150, 8): _pointer(party[0]),
            (CONTROLLER + 0x158, 8): _pointer(party[1]),
            (CONTROLLER + 0x160, 8): _pointer(party[2]),
            (active + 0x178, 8): _pointer(component),
            (component + 0x10, 24): _pointer(class_pointer) + b"\x00" * 8 + _pointer(owner_value),
            (class_pointer + 0x18, 8): comparison_index.to_bytes(4, "little") + number.to_bytes(4, "little"),
            (POOL + 0x8, 8): current_block.to_bytes(4, "little") + current_cursor.to_bytes(4, "little"),
            (POOL + 0x10 + current_block * 8, 16): _pointer(current_block_pointer) + _pointer(next_block),
            (POOL + 0x10 + name_block * 8, 8): _pointer(selected_block),
            (selected_block + entry_offset, 2): header_value.to_bytes(2, "little"),
            (selected_block + entry_offset + 2, len(payload)): payload,
        }
        return SyntheticReader(payloads)

    def _verify(
        self,
        reader: SyntheticReader,
        *,
        session: BuildValidationSession | None = None,
        active_profile: ActiveSlotObservationProfile | None = None,
        combo_profile: ComboVerifierProfile | None = None,
        verified: bool = True,
    ) -> tuple[ComboVerifierResult, BuildValidationSession]:
        owned = session or self._session()[0]
        result = verify_active_combo_component(
            owned,
            self._verified(verified),
            active_profile or self._active_profile(),
            combo_profile or self._combo_profile(),
            lambda _: reader,
        )
        return result, owned

    def test_stable_expected_class_owner_and_all_three_active_slots(self) -> None:
        for slot in (1, 2, 3):
            with self.subTest(slot=slot):
                reader = self._reader(slot=slot)
                result, session = self._verify(reader)
                try:
                    self.assertEqual(result.status, ComboVerifierStatus.CONFIRMED)
                    self.assertEqual(result.class_relation, ComboClassRelation.EXPECTED)
                    self.assertEqual(result.ownership_relation, ComboOwnershipRelation.ACTIVE_MEMBER)
                    self.assertEqual(result.geometry_state, ComboGeometryState.VALIDATED)
                    self.assertEqual(result.sample_stability, ComboSampleStability.STABLE)
                    self.assertIsNone(result.sample_change)
                    self.assertEqual(len(reader.calls), 38)
                finally:
                    session.close()

    def test_stable_different_class_is_different_without_fallback(self) -> None:
        different = b"OtherComboCompName"
        self.assertEqual(len(different), len(EXPECTED))
        reader = self._reader(payload=different)
        result, session = self._verify(reader)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.DIFFERENT)
            self.assertEqual(result.class_relation, ComboClassRelation.DIFFERENT)
            self.assertEqual(result.reason, ComboVerifierReason.DIFFERENT_CLASS)
            self.assertEqual(len(reader.calls), 38)
        finally:
            session.close()

    def test_not_requested_is_entirely_categorical(self) -> None:
        result = ComboVerifierResult.not_requested()
        self.assertEqual(result.status, ComboVerifierStatus.NOT_REQUESTED)
        self.assertEqual(
            [field.name for field in fields(result)],
            ["status", "class_relation", "ownership_relation", "geometry_state", "sample_stability", "sample_change", "reason"],
        )

    def test_profile_parsing_rejects_every_strict_category(self) -> None:
        cases: list[tuple[ComboProfileErrorReason, dict[str, object]]] = []
        unknown = self._combo_raw(); unknown["signal_offset"] = "0x1"
        cases.append((ComboProfileErrorReason.UNKNOWN_FIELD, unknown))
        missing = self._combo_raw(); del missing["entry"]
        cases.append((ComboProfileErrorReason.MISSING_FIELD, missing))
        boolean = self._combo_raw(); boolean["format_version"] = True
        cases.append((ComboProfileErrorReason.MALFORMED, boolean))
        malformed = self._combo_raw(); malformed["combo_component_offset"] = 0x178
        cases.append((ComboProfileErrorReason.MALFORMED, malformed))
        unsupported = self._combo_raw(); unsupported["format_version"] = 2
        cases.append((ComboProfileErrorReason.UNSUPPORTED_VERSION, unsupported))
        range_invalid = self._combo_raw(); range_invalid["combo_component_offset"] = "0x10000"
        cases.append((ComboProfileErrorReason.RANGE_INVALID, range_invalid))
        cross = self._combo_raw(); cast_uobject = cross["uobject"]
        assert isinstance(cast_uobject, dict); cast_uobject["outer_private_offset"] = "0x28"
        cases.append((ComboProfileErrorReason.CROSS_FIELD_INVALID, cross))
        changed_expected = self._combo_raw()
        changed_expected["expected_class_name"] = "OtherComboCompName"
        cases.append((ComboProfileErrorReason.CROSS_FIELD_INVALID, changed_expected))
        nested_unknown = self._combo_raw(); cast_entry = nested_unknown["entry"]
        assert isinstance(cast_entry, dict); cast_entry["cooldown"] = 1
        cases.append((ComboProfileErrorReason.UNKNOWN_FIELD, nested_unknown))
        for expected_reason, raw in cases:
            with self.subTest(expected_reason=expected_reason):
                with self.assertRaises(ComboVerifierProfileFormatError) as raised:
                    ComboVerifierProfile.parse(raw)
                self.assertEqual(raised.exception.reason, expected_reason)

    def test_profile_load_rejects_duplicate_malformed_and_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            duplicate = root / "duplicate.json"
            duplicate.write_text('{"format_version":1,"format_version":1}', encoding="utf-8")
            malformed = root / "malformed.json"
            malformed.write_text("{", encoding="utf-8")
            cases = (
                (duplicate, ComboProfileErrorReason.DUPLICATE_FIELD),
                (malformed, ComboProfileErrorReason.MALFORMED),
                (root / "missing.json", ComboProfileErrorReason.UNAVAILABLE),
            )
            for path, expected in cases:
                with self.subTest(path=path), self.assertRaises(ComboVerifierProfileFormatError) as raised:
                    ComboVerifierProfile.load(path)
                self.assertEqual(raised.exception.reason, expected)

    def test_prerequisites_refuse_before_reader_construction(self) -> None:
        cases: list[tuple[BuildValidationSession, ReadPathVerificationResult, ActiveSlotObservationProfile, ComboVerifierProfile, ComboVerifierReason]] = []
        unvalidated = self._session(accepted=False)[0]
        cases.append((unvalidated, self._verified(), self._active_profile(), self._combo_profile(), ComboVerifierReason.BUILD_NOT_VALIDATED))
        unverified = self._session()[0]
        cases.append((unverified, self._verified(False), self._active_profile(), self._combo_profile(), ComboVerifierReason.READ_PATH_NOT_VERIFIED))
        closed = self._session(closed=True)[0]
        cases.append((closed, self._verified(), self._active_profile(), self._combo_profile(), ComboVerifierReason.HANDLE_UNAVAILABLE))
        invalid_base = self._session(module_base=0)[0]
        cases.append((invalid_base, self._verified(), self._active_profile(), self._combo_profile(), ComboVerifierReason.MODULE_BASE_UNAVAILABLE))
        active_mismatch = ActiveSlotObservationProfile.parse({**self._active_raw(), "build_executable_sha256": "a" * 64})
        active_session = self._session()[0]
        cases.append((active_session, self._verified(), active_mismatch, self._combo_profile(), ComboVerifierReason.ACTIVE_PROFILE_MISMATCH))
        combo_raw = self._combo_raw(); combo_raw["build_executable_sha256"] = "b" * 64
        combo_session = self._session()[0]
        cases.append((combo_session, self._verified(), self._active_profile(), ComboVerifierProfile.parse(combo_raw), ComboVerifierReason.COMBO_PROFILE_MISMATCH))
        for session, verification, active_profile, combo_profile, reason in cases:
            factory_calls: list[object] = []
            try:
                result = verify_active_combo_component(
                    session, verification, active_profile, combo_profile,
                    lambda value: factory_calls.append(value),
                )
                self.assertEqual(result.status, ComboVerifierStatus.REFUSED)
                self.assertEqual(result.reason, reason)
                self.assertEqual(factory_calls, [])
            finally:
                session.close()

    def test_cli_requires_all_five_gates_and_no_target_profiles(self) -> None:
        valid = [
            "--build-profile", "build.json",
            "--verify-read-path",
            "--observation-profile", "active.json",
            "--combo-verifier-profile", "combo.json",
            "--verify-active-combo-component",
        ]
        args = parse_args(valid)
        self.assertTrue(args.verify_active_combo_component)
        self.assertIsNone(args.target_observation_profile)
        for removed in (0, 2, 3, 5, 7):
            command = valid.copy()
            if removed in (0, 3, 5):
                del command[removed:removed + 2]
            else:
                del command[removed]
            with self.subTest(command=command), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(command)
        for observation_flag in ("--observe-active-slot", "--observe-target-lock"):
            command = valid + [observation_flag]
            if observation_flag == "--observe-target-lock":
                command += ["--target-observation-profile", "target.json"]
            with self.subTest(observation_flag=observation_flag), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    parse_args(command)

    def test_party_null_duplicate_and_index_disagreement_are_unavailable(self) -> None:
        readers = (
            self._reader(party=(0, PARTY[1], PARTY[2]), pawn=PARTY[1], acknowledged=PARTY[1]),
            self._reader(party=(PARTY[0], PARTY[0], PARTY[2])),
            self._reader(slot=1),
        )
        readers[2].overrides[(CONTROLLER + 0x148, 1, 1)] = _success(b"\x02")
        for reader in readers:
            result, session = self._verify(reader)
            try:
                self.assertEqual(result.status, ComboVerifierStatus.UNAVAILABLE)
            finally:
                session.close()

    def test_changing_party_evidence_is_unavailable(self) -> None:
        reader = self._reader()
        reader.overrides[(CONTROLLER + 0x148, 1, 2)] = _success(b"\x01")
        result, session = self._verify(reader)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.UNAVAILABLE)
        finally:
            session.close()

    def test_null_component_and_invalid_class_pointers_are_unavailable(self) -> None:
        readers = [self._reader(component=0)]
        for pointer in (0, 0x22000001, 0x800000000000):
            readers.append(self._reader(class_pointer=pointer))
        for reader in readers:
            result, session = self._verify(reader)
            try:
                self.assertEqual(result.status, ComboVerifierStatus.UNAVAILABLE)
                self.assertIn(result.reason, (ComboVerifierReason.POINTER_UNAVAILABLE, ComboVerifierReason.BACKEND_FAILURE))
            finally:
                session.close()

    def test_stable_different_immediate_outer_is_different(self) -> None:
        reader = self._reader(owner=0x20008000)
        result, session = self._verify(reader)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.DIFFERENT)
            self.assertEqual(result.ownership_relation, ComboOwnershipRelation.DIFFERENT)
            self.assertEqual(result.reason, ComboVerifierReason.OWNERSHIP_DIFFERENT)
        finally:
            session.close()

    def test_invalid_and_non_discriminating_fname_indices_and_number_refuse(self) -> None:
        cases = (
            (self._reader(comparison_index=0), ComboVerifierReason.FNAME_INDEX_INVALID),
            (self._reader(comparison_index=0x80000000), ComboVerifierReason.FNAME_INDEX_INVALID),
            (self._reader(comparison_index=1), ComboVerifierReason.GEOMETRY_NON_DISCRIMINATING),
            (self._reader(number=1), ComboVerifierReason.FNAME_NUMBER_NONZERO),
        )
        for reader, reason in cases:
            result, session = self._verify(reader)
            try:
                self.assertEqual(result.status, ComboVerifierStatus.REFUSED)
                self.assertEqual(result.reason, reason)
                if reason is ComboVerifierReason.GEOMETRY_NON_DISCRIMINATING:
                    self.assertEqual(result.geometry_state, ComboGeometryState.NON_DISCRIMINATING)
            finally:
                session.close()

    def test_allocator_block_cursor_sentinel_and_block_pointer_validation(self) -> None:
        readers = (
            self._reader(current_block=8191),
            self._reader(current_cursor=0),
            self._reader(current_cursor=3),
            self._reader(next_block=0x25000000),
            self._reader(current_block_pointer=0),
            self._reader(name_block_pointer=0),
            self._reader(comparison_index=0x30003, current_block=2),
        )
        for reader in readers:
            result, session = self._verify(reader)
            try:
                self.assertIn(result.status, (ComboVerifierStatus.REFUSED, ComboVerifierStatus.UNAVAILABLE, ComboVerifierStatus.ERROR))
            finally:
                session.close()

    def test_header_length_range_encoding_nul_and_wide_entries_refuse(self) -> None:
        readers = (
            self._reader(header=1),
            self._reader(header=0),
            self._reader(header=(17 << 6)),
            self._reader(
                comparison_index=0x20003,
                current_block=2,
                current_cursor=8,
                current_block_pointer=NAME_BLOCK,
            ),
            self._reader(payload=b"DsPCComboComponen\x80"),
            self._reader(payload=b"DsPCComboComponen\x00"),
            self._reader(payload=b"DsPCCombo-Componen"),
        )
        for reader in readers:
            result, session = self._verify(reader)
            try:
                self.assertEqual(result.status, ComboVerifierStatus.REFUSED)
                self.assertIn(result.reason, (
                    ComboVerifierReason.ENTRY_WIDE,
                    ComboVerifierReason.ENTRY_HEADER_INVALID,
                    ComboVerifierReason.ENTRY_LENGTH_DIFFERENT,
                    ComboVerifierReason.ENTRY_RANGE_INVALID,
                    ComboVerifierReason.PAYLOAD_INVALID,
                ))
            finally:
                session.close()

    def test_entry_offset_below_block_ceiling_is_enforced(self) -> None:
        reader = self._reader(comparison_index=0x1FFFF)
        result, session = self._verify(reader)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.REFUSED)
            self.assertEqual(result.reason, ComboVerifierReason.ENTRY_RANGE_INVALID)
        finally:
            session.close()

    def test_partial_read_at_every_category_in_either_sample(self) -> None:
        for call_number in range(1, 39):
            with self.subTest(call_number=call_number):
                reader = self._reader()
                reader.failure_at = call_number
                result, session = self._verify(reader)
                try:
                    self.assertEqual(result.status, ComboVerifierStatus.UNAVAILABLE)
                    self.assertLessEqual(len(reader.calls), 38)
                finally:
                    session.close()

    def test_authoritative_sample_changes_are_categorized_and_unavailable(self) -> None:
        cases: list[
            tuple[
                SyntheticReader,
                Callable[[SyntheticReader], None],
                ComboSampleChange,
            ]
        ] = []

        active_reader = self._reader(owner=0x20008000)

        def active_party_change(reader: SyntheticReader) -> None:
            reader.overrides[(CONTROLLER + 0x148, 1, 2)] = _success(b"\x01")
            reader.overrides[(CONTROLLER + 0x138, 8, 2)] = _success(
                _pointer(PARTY[1])
            )
            reader.overrides[(CONTROLLER + 0x140, 8, 2)] = _success(
                _pointer(PARTY[1])
            )
            reader.payloads[(PARTY[1] + 0x178, 8)] = _pointer(COMPONENT)

        cases.append((
            active_reader,
            active_party_change,
            ComboSampleChange.ACTIVE_PARTY_CHANGED,
        ))

        def component_change(reader: SyntheticReader) -> None:
            second = 0x21001000
            reader.overrides[(PARTY[0] + 0x178, 8, 2)] = _success(
                _pointer(second)
            )
            reader.payloads[(second + 0x10, 24)] = (
                _pointer(CLASS) + b"\x00" * 8 + _pointer(PARTY[0])
            )

        cases.append((
            self._reader(),
            component_change,
            ComboSampleChange.COMPONENT_CHANGED,
        ))
        cases.append((
            self._reader(),
            lambda reader: reader.overrides.__setitem__(
                (COMPONENT + 0x10, 24, 2),
                _success(
                    _pointer(CLASS) + b"\x00" * 8 + _pointer(0x20008000)
                ),
            ),
            ComboSampleChange.OWNERSHIP_CHANGED,
        ))

        second_class = 0x22001000

        def class_pointer_change(reader: SyntheticReader) -> None:
            reader.overrides[(COMPONENT + 0x10, 24, 2)] = _success(
                _pointer(second_class) + b"\x00" * 8 + _pointer(PARTY[0])
            )
            reader.payloads[(second_class + 0x18, 8)] = (
                (0x10003).to_bytes(4, "little") + b"\x00" * 4
            )

        cases.append((
            self._reader(),
            class_pointer_change,
            ComboSampleChange.CLASS_POINTER_CHANGED,
        ))

        def class_fname_change(reader: SyntheticReader) -> None:
            reader.overrides[(CLASS + 0x18, 8, 2)] = _success(
                (0x10004).to_bytes(4, "little") + b"\x00" * 4
            )
            reader.payloads[(NAME_BLOCK + 8, 2)] = (
                len(EXPECTED) << 6
            ).to_bytes(2, "little")
            reader.payloads[(NAME_BLOCK + 10, len(EXPECTED))] = EXPECTED

        cases.append((
            self._reader(),
            class_fname_change,
            ComboSampleChange.CLASS_FNAME_CHANGED,
        ))
        cases.append((
            self._reader(),
            lambda reader: reader.overrides.__setitem__(
                (NAME_BLOCK + 6, 2, 2),
                _success(((len(EXPECTED) << 6) | 2).to_bytes(2, "little")),
            ),
            ComboSampleChange.FNAME_ENTRY_CHANGED,
        ))
        cases.append((
            self._reader(),
            lambda reader: reader.overrides.__setitem__(
                (COMPONENT + 0x10, 24, 2),
                _success(
                    _pointer(CLASS) + b"\x01" + b"\x00" * 7 + _pointer(PARTY[0])
                ),
            ),
            ComboSampleChange.UNKNOWN,
        ))

        def multiple_change(reader: SyntheticReader) -> None:
            second = 0x21001000
            reader.overrides[(PARTY[0] + 0x178, 8, 2)] = _success(
                _pointer(second)
            )
            reader.payloads[(second + 0x10, 24)] = (
                _pointer(second_class) + b"\x00" * 8 + _pointer(PARTY[0])
            )
            reader.payloads[(second_class + 0x18, 8)] = (
                (0x10003).to_bytes(4, "little") + b"\x00" * 4
            )

        cases.append((
            self._reader(),
            multiple_change,
            ComboSampleChange.MULTIPLE_CHANGED,
        ))

        for reader, mutate, expected_change in cases:
            with self.subTest(expected_change=expected_change):
                mutate(reader)
                result, session = self._verify(reader)
                try:
                    self.assertEqual(result.status, ComboVerifierStatus.UNAVAILABLE)
                    self.assertEqual(
                        result.sample_stability,
                        ComboSampleStability.CHANGED,
                    )
                    self.assertEqual(result.sample_change, expected_change)
                    self.assertEqual(
                        result.reason,
                        ComboVerifierReason.SAMPLES_CHANGED,
                    )
                    self.assertEqual(len(reader.calls), 38)
                finally:
                    session.close()

    def test_pool_state_changes_are_independent_bounds_with_no_extra_reads(self) -> None:
        cursor_change = self._reader()
        cursor_change.overrides[(POOL + 0x8, 8, 2)] = _success(
            (2).to_bytes(4, "little") + (0x102).to_bytes(4, "little")
        )

        block_rollover = self._reader()
        block_rollover.overrides[(POOL + 0x8, 8, 2)] = _success(
            (3).to_bytes(4, "little") + (2).to_bytes(4, "little")
        )
        block_rollover.payloads[(POOL + 0x10 + 3 * 8, 16)] = (
            _pointer(0x25000000) + _pointer(0)
        )

        for reader in (cursor_change, block_rollover):
            with self.subTest(reader=reader):
                result, session = self._verify(reader)
                try:
                    self.assertEqual(result.status, ComboVerifierStatus.CONFIRMED)
                    self.assertEqual(
                        result.sample_stability,
                        ComboSampleStability.CHANGED,
                    )
                    self.assertEqual(
                        result.sample_change,
                        ComboSampleChange.POOL_STATE_CHANGED,
                    )
                    self.assertEqual(result.reason, ComboVerifierReason.EXPECTED_CLASS)
                    self.assertEqual(len(reader.calls), 38)
                finally:
                    session.close()

    def test_exact_worst_case_and_safe_reuse_counts(self) -> None:
        worst = self._reader()
        result, session = self._verify(worst)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.CONFIRMED)
            self.assertEqual(len(worst.calls), 38)
        finally:
            session.close()
        reused = self._reader(
            comparison_index=0x20003,
            current_block=2,
            current_block_pointer=NAME_BLOCK,
        )
        result, session = self._verify(reused)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.CONFIRMED)
            self.assertEqual(len(reused.calls), 36)
        finally:
            session.close()

    def test_complete_invocation_is_one_pe_read_plus_exactly_38_verifier_reads(self) -> None:
        reader = self._reader()
        reader.payloads[(MODULE_BASE, 2)] = b"MZ"
        session, _ = self._session()
        try:
            verification = verify_read_path(session, lambda _: reader)
            result = verify_active_combo_component(
                session,
                verification,
                self._active_profile(),
                self._combo_profile(),
                lambda _: reader,
            )
            self.assertEqual(verification.state, ReadPathVerificationState.VERIFIED)
            self.assertEqual(result.status, ComboVerifierStatus.CONFIRMED)
            self.assertEqual(reader.calls[0], (MODULE_BASE, 2))
            self.assertEqual(len(reader.calls), 39)
        finally:
            session.close()

    def test_budget_refuses_before_exceeding_each_ceiling(self) -> None:
        underlying = self._reader()
        budget = _BudgetedReader(underlying)
        budget.begin_sample()
        for _ in range(19):
            budget.read(MODULE_BASE + 0x100, 8)
        with self.assertRaises(_VerifierStopped) as raised:
            budget.read(MODULE_BASE + 0x100, 8)
        self.assertEqual(raised.exception.result.reason, ComboVerifierReason.READ_CEILING)
        self.assertEqual(len(underlying.calls), 19)

        budget = _BudgetedReader(underlying)
        for _ in range(2):
            budget.begin_sample()
            for _ in range(19):
                budget.read(MODULE_BASE + 0x100, 8)
        budget.begin_sample()
        with self.assertRaises(_VerifierStopped):
            budget.read(MODULE_BASE + 0x100, 8)
        self.assertEqual(budget.total_reads, 38)

    def test_checked_unsigned_arithmetic_rejects_every_overflow_shape(self) -> None:
        operations = (
            lambda: _checked_add(0x00007FFFFFFFFFF8, 8),
            lambda: _checked_add_small((1 << 64) - 1, 1),
            lambda: _checked_multiply(1 << 63, 3),
            lambda: _checked_multiply(-1, 8),
        )
        for operation in operations:
            with self.assertRaises(_VerifierStopped) as raised:
                operation()
            self.assertEqual(raised.exception.result.reason, ComboVerifierReason.ARITHMETIC_INVALID)

    def test_backend_and_unexpected_exception_details_are_sanitized(self) -> None:
        backend_reader = self._reader()
        backend_reader.overrides[(PARTY[0] + 0x178, 8, 1)] = MemoryReadResult(
            MemoryReadState.ERROR, MemoryReadReason.BACKEND_FAILURE,
            "Win32 handle 0xDEADBEEF private exception",
        )
        result, session = self._verify(backend_reader)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.ERROR)
            self.assertEqual(result.reason, ComboVerifierReason.BACKEND_FAILURE)
            self.assertNotIn("DEADBEEF", result.reason.value)
        finally:
            session.close()

        exploding = self._reader(); exploding.raise_at = 12
        result, session = self._verify(exploding)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.ERROR)
            self.assertEqual(result.reason, ComboVerifierReason.UNEXPECTED_FAILURE)
        finally:
            session.close()

    def test_only_active_component_is_read_and_no_prohibited_service_is_accessed(self) -> None:
        reader = self._reader(slot=2)
        result, session = self._verify(reader)
        try:
            self.assertEqual(result.status, ComboVerifierStatus.CONFIRMED)
            component_reads = [address for address, length in reader.calls if length == 8 and address in {member + 0x178 for member in PARTY}]
            self.assertEqual(component_reads, [PARTY[1] + 0x178, PARTY[1] + 0x178])
            prohibited_services = (
                "read_signal", "read_cooldown", "read_combat", "read_target",
                "scan", "enumerate", "write", "send_input", "hook", "inject",
                "allocate", "protect", "create_thread",
            )
            self.assertTrue(all(not hasattr(reader, name) for name in prohibited_services))
        finally:
            session.close()

    def test_ui_and_latest_event_are_categorical_and_do_not_expose_name(self) -> None:
        application = QApplication.instance() or QApplication([])
        reader = self._reader()
        reader.overrides[(POOL + 0x8, 8, 2)] = _success(
            (2).to_bytes(4, "little") + (0x102).to_bytes(4, "little")
        )
        result, session = self._verify(reader)
        engine = CombatEngine(
            BuildValidationMemoryService(
                session,
                self._verified(),
                combo_verification=result,
            ),
            DisabledInputService(),
        )
        window = MainWindow(engine)
        try:
            window.show(); application.processEvents()
            combined = window._combo_component_value.text() + " " + engine.snapshot().last_event
            self.assertIn("Confirmed — expected component class", combined)
            self.assertIn("proves only the component prerequisite", combined)
            self.assertIn(ComboSampleChange.POOL_STATE_CHANGED.value, combined)
            self.assertNotIn(EXPECTED.decode("ascii"), combined)
            self.assertNotIn("0x", combined)
            self.assertFalse(engine.snapshot().memory.state_available)
        finally:
            window.close(); application.processEvents()


if __name__ == "__main__":
    unittest.main()
