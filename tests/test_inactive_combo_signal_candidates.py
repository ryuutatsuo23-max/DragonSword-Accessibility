from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import fields
import copy
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import build_engine, parse_args
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.active_slot import ActiveSlotObservationProfile
from dragonsword_accessibility.memory.build_validation import (
    BuildValidationResult,
    BuildValidationSession,
    ExecutableIdentity,
    ValidationReason,
)
from dragonsword_accessibility.memory.combo_component import (
    ComboVerifierProfile,
    _BudgetedReader,
    _VerifierStopped,
)
from dragonsword_accessibility.memory.combo_signal_candidates import (
    ComboSignalCandidateProfile,
)
from dragonsword_accessibility.memory.inactive_combo_signal_candidates import (
    observe_inactive_combo_signal_candidates,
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
    InactiveComboSignalCandidateReason,
    InactiveComboSignalCandidateResult,
    InactiveComboSignalCandidateStatus,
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
COMPONENTS = (0x21000000, 0x21001000, 0x21002000)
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
        raise AssertionError("Inactive-candidate tests use only the injected reader")

    def close_handle(self, _: object) -> None:
        pass


class SyntheticReader:
    def __init__(self, payloads: dict[tuple[int, int], bytes]) -> None:
        self.payloads = payloads
        self.calls: list[tuple[int, int]] = []
        self.overrides: dict[tuple[int, int, int], MemoryReadResult] = {}
        self.call_overrides: dict[int, MemoryReadResult] = {}
        self.raise_at: int | None = None
        self._counts: dict[tuple[int, int], int] = {}

    def read(self, address: int, length: int) -> MemoryReadResult:
        self.calls.append((address, length))
        call_number = len(self.calls)
        if self.raise_at == call_number:
            raise OSError("private native exception at 0xDEADBEEF")
        call_override = self.call_overrides.get(call_number)
        if call_override is not None:
            return call_override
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


class InactiveComboSignalCandidateTests(unittest.TestCase):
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
        module_base: int | None = MODULE_BASE,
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
                module_base=module_base,
            ),
            digest,
        )
        return BuildValidationSession(result, process)

    def _verified(self, value: bool = True) -> ReadPathVerificationResult:
        return ReadPathVerificationResult(
            ReadPathVerificationState.VERIFIED if value else ReadPathVerificationState.REFUSED,
            (
                ReadPathVerificationReason.PE_SIGNATURE_MATCH
                if value
                else ReadPathVerificationReason.SIGNATURE_MISMATCH
            ),
            "Synthetic read-path state.",
        )

    def _reader(
        self,
        *,
        active_slot: int = 1,
        selected_slot: int = 2,
        candidate_a: int = -1,
        candidate_b: int = 1,
        component: int | None = None,
        class_pointer: int = CLASS,
        owner: int | None = None,
        class_name: bytes = EXPECTED,
    ) -> SyntheticReader:
        active = PARTY[active_slot - 1]
        selected = PARTY[selected_slot - 1]
        component_value = COMPONENTS[selected_slot - 1] if component is None else component
        owner_value = selected if owner is None else owner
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
            (CONTROLLER + 0x148, 1): bytes((active_slot - 1,)),
            (CONTROLLER + 0x138, 8): _pointer(active),
            (CONTROLLER + 0x140, 8): _pointer(active),
            (CONTROLLER + 0x150, 8): _pointer(PARTY[0]),
            (CONTROLLER + 0x158, 8): _pointer(PARTY[1]),
            (CONTROLLER + 0x160, 8): _pointer(PARTY[2]),
            (selected + 0x178, 8): _pointer(component_value),
            (component_value + 0x10, 24): _pointer(class_pointer)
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
            (NAME_BLOCK + entry_offset, 2): (len(class_name) << 6).to_bytes(
                2, "little"
            ),
            (NAME_BLOCK + entry_offset + 2, len(class_name)): class_name,
            (component_value + CANDIDATE_OFFSET, 2): _signed_pair(
                candidate_a, candidate_b
            ),
        }
        # Bait evidence exists for the unselected members, but must never be used.
        for slot, member in enumerate(PARTY, start=1):
            if slot != selected_slot:
                payloads[(member + 0x178, 8)] = _pointer(COMPONENTS[slot - 1])
                payloads[(COMPONENTS[slot - 1] + CANDIDATE_OFFSET, 2)] = b"\x55\x66"
        return SyntheticReader(payloads)

    def _observe(
        self,
        reader: SyntheticReader,
        *,
        selected_slot: object = 2,
        session: BuildValidationSession | None = None,
        verification: ReadPathVerificationResult | None = None,
        active_profile: ActiveSlotObservationProfile | None = None,
        combo_profile: ComboVerifierProfile | None = None,
        signal_profile: ComboSignalCandidateProfile | None = None,
    ) -> tuple[InactiveComboSignalCandidateResult, BuildValidationSession]:
        owned = session or self._session()
        result = observe_inactive_combo_signal_candidates(
            owned,
            verification or self._verified(),
            active_profile or ActiveSlotObservationProfile.parse(self._active_raw()),
            combo_profile or ComboVerifierProfile.parse(self._combo_raw()),
            signal_profile or ComboSignalCandidateProfile.parse(self._signal_raw()),
            selected_slot,
            lambda _: reader,
        )
        return result, owned

    def _assert_no_values(self, result: InactiveComboSignalCandidateResult) -> None:
        self.assertIsNone(result.selected_party_slot)
        self.assertIsNone(result.candidate_a)
        self.assertIsNone(result.candidate_b)

    def test_success_for_selected_inactive_slots_one_two_and_three(self) -> None:
        cases = ((1, 2, -128, 127), (2, 1, 0, -1), (3, 1, 127, -128))
        for selected, active, first, second in cases:
            with self.subTest(selected=selected, active=active):
                reader = self._reader(
                    active_slot=active,
                    selected_slot=selected,
                    candidate_a=first,
                    candidate_b=second,
                )
                result, session = self._observe(reader, selected_slot=selected)
                try:
                    self.assertEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
                    self.assertEqual(result.selected_party_slot, selected)
                    self.assertEqual((result.candidate_a, result.candidate_b), (first, second))
                    self.assertEqual(result.proof_stability, ComboSampleStability.STABLE)
                    self.assertEqual(len(reader.calls), 40)
                finally:
                    session.close()

    def test_selected_slot_active_in_either_sample_is_refused(self) -> None:
        first_reader = self._reader(active_slot=2, selected_slot=2)
        result, session = self._observe(first_reader, selected_slot=2)
        try:
            self.assertEqual(result.reason, InactiveComboSignalCandidateReason.INVALID_OR_ACTIVE_SLOT)
            self.assertEqual(len(first_reader.calls), 11)
            self._assert_no_values(result)
        finally:
            session.close()

        second_reader = self._reader(active_slot=1, selected_slot=2)
        second_reader.overrides[(CONTROLLER + 0x148, 1, 2)] = _success(b"\x01")
        second_reader.overrides[(CONTROLLER + 0x138, 8, 2)] = _success(_pointer(PARTY[1]))
        second_reader.overrides[(CONTROLLER + 0x140, 8, 2)] = _success(_pointer(PARTY[1]))
        result, session = self._observe(second_reader, selected_slot=2)
        try:
            self.assertEqual(result.reason, InactiveComboSignalCandidateReason.INVALID_OR_ACTIVE_SLOT)
            self.assertEqual(len(second_reader.calls), 31)
            self._assert_no_values(result)
        finally:
            session.close()

    def test_only_selected_inactive_component_and_candidate_pair_are_read(self) -> None:
        reader = self._reader(active_slot=1, selected_slot=3)
        result, session = self._observe(reader, selected_slot=3)
        try:
            self.assertEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
            expected_sample = [
                (MODULE_BASE + 0x100, 8),
                (WORLD + 0x120, 8),
                (GAME_INSTANCE + 0x128, 12),
                (LOCAL_PLAYERS_DATA, 8),
                (LOCAL_PLAYER + 0x130, 8),
                (CONTROLLER + 0x148, 1),
                (CONTROLLER + 0x138, 8),
                (CONTROLLER + 0x140, 8),
                (CONTROLLER + 0x150, 8),
                (CONTROLLER + 0x158, 8),
                (CONTROLLER + 0x160, 8),
                (PARTY[2] + 0x178, 8),
                (COMPONENTS[2] + 0x10, 24),
                (CLASS + 0x18, 8),
                (POOL + 0x8, 8),
                (POOL + 0x10 + 2 * 8, 16),
                (POOL + 0x10 + 1 * 8, 8),
                (NAME_BLOCK + 6, 2),
                (NAME_BLOCK + 8, len(EXPECTED)),
                (COMPONENTS[2] + CANDIDATE_OFFSET, 2),
            ]
            self.assertEqual(reader.calls, expected_sample * 2)
            component_addresses = {member + 0x178 for member in PARTY}
            self.assertEqual(
                [call for call in reader.calls if call[0] in component_addresses],
                [(PARTY[2] + 0x178, 8)] * 2,
            )
            candidate_addresses = {
                component + CANDIDATE_OFFSET for component in COMPONENTS
            }
            self.assertEqual(
                [call for call in reader.calls if call[0] in candidate_addresses],
                [(COMPONENTS[2] + CANDIDATE_OFFSET, 2)] * 2,
            )
            self.assertNotIn((PARTY[0] + 0x178, 8), reader.calls)
            self.assertNotIn((PARTY[1] + 0x178, 8), reader.calls)
        finally:
            session.close()

    def test_invalid_programmatic_slots_and_conflicts_fail_closed(self) -> None:
        for invalid in (True, False, None, 0, -1, 4, 99, "2"):
            reader = self._reader()
            result, session = self._observe(reader, selected_slot=invalid)
            try:
                self.assertEqual(result.reason, InactiveComboSignalCandidateReason.INVALID_OR_ACTIVE_SLOT)
                self.assertEqual(reader.calls, [])
                self._assert_no_values(result)
            finally:
                session.close()

        with self.assertRaises(RuntimeError):
            build_engine(
                observe_active_slot_requested=True,
                observe_inactive_combo_signal_candidates_requested=True,
                inactive_party_slot=2,
            )

    def test_strict_cli_prerequisites_slot_count_and_mutual_exclusion(self) -> None:
        required = [
            "--build-profile", "build.json",
            "--verify-read-path",
            "--observation-profile", "active.json",
            "--combo-verifier-profile", "combo.json",
            "--combo-signal-candidate-profile", "signals.json",
            "--observe-inactive-combo-signal-candidates",
            "--inactive-party-slot", "2",
        ]
        args = parse_args(required)
        self.assertTrue(args.observe_inactive_combo_signal_candidates)
        self.assertEqual(args.inactive_party_slot, 2)
        for argv in (
            ["--observe-inactive-combo-signal-candidates"],
            required[:-2],
            required + ["--inactive-party-slot", "3"],
            ["--inactive-party-slot", "2"],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(argv)
        for conflicting in (
            "--observe-active-slot",
            "--observe-target-lock",
            "--verify-active-combo-component",
            "--observe-combo-signal-candidates",
        ):
            with self.subTest(conflicting=conflicting), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_args(required + [conflicting])

    def test_prerequisite_refusals_precede_candidate_reader_construction(self) -> None:
        active_profile = ActiveSlotObservationProfile.parse(self._active_raw())
        combo_profile = ComboVerifierProfile.parse(self._combo_raw())
        signal_profile = ComboSignalCandidateProfile.parse(self._signal_raw())

        cases: list[
            tuple[
                BuildValidationSession,
                ReadPathVerificationResult,
                ActiveSlotObservationProfile,
                ComboVerifierProfile,
                ComboSignalCandidateProfile,
            ]
        ] = []
        cases.append((self._session(accepted=False), self._verified(), active_profile, combo_profile, signal_profile))
        cases.append((self._session(), self._verified(False), active_profile, combo_profile, signal_profile))
        closed = self._session(); closed.close()
        cases.append((closed, self._verified(), active_profile, combo_profile, signal_profile))
        cases.append((self._session(module_base=None), self._verified(), active_profile, combo_profile, signal_profile))
        wrong_active = copy.deepcopy(self._active_raw()); wrong_active["build_executable_sha256"] = "1" * 64
        cases.append((self._session(), self._verified(), ActiveSlotObservationProfile.parse(wrong_active), combo_profile, signal_profile))
        wrong_combo = copy.deepcopy(self._combo_raw()); wrong_combo["build_executable_sha256"] = "1" * 64
        cases.append((self._session(), self._verified(), active_profile, ComboVerifierProfile.parse(wrong_combo), signal_profile))
        wrong_signal = copy.deepcopy(self._signal_raw()); wrong_signal["build_executable_sha256"] = "1" * 64
        cases.append((self._session(), self._verified(), active_profile, combo_profile, ComboSignalCandidateProfile.parse(wrong_signal)))

        for session, verification, active, combo, signal in cases:
            factory_called = False

            def factory(_: BuildValidationSession) -> SyntheticReader:
                nonlocal factory_called
                factory_called = True
                return self._reader()

            try:
                result = observe_inactive_combo_signal_candidates(
                    session, verification, active, combo, signal, 2, factory
                )
                self.assertFalse(factory_called)
                self.assertNotEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
                self._assert_no_values(result)
            finally:
                session.close()

    def test_wrong_class_and_wrong_immediate_owner_fail_before_candidates(self) -> None:
        for reader in (
            self._reader(class_name=b"XsPCComboComponent"),
            self._reader(owner=PARTY[2]),
        ):
            result, session = self._observe(reader)
            try:
                self.assertEqual(result.reason, InactiveComboSignalCandidateReason.COMPONENT_PROOF_FAILED)
                self.assertNotIn((COMPONENTS[1] + CANDIDATE_OFFSET, 2), reader.calls)
                self._assert_no_values(result)
            finally:
                session.close()

    def test_invalid_party_component_class_and_owner_evidence_fails_closed(self) -> None:
        mutations = []
        mutations.append(lambda reader: reader.payloads.__setitem__((CONTROLLER + 0x158, 8), _pointer(PARTY[0])))
        mutations.append(lambda reader: reader.payloads.__setitem__((CONTROLLER + 0x140, 8), _pointer(PARTY[2])))
        mutations.append(lambda reader: reader.payloads.__setitem__((PARTY[1] + 0x178, 8), _pointer(0)))
        mutations.append(lambda reader: reader.payloads.__setitem__((PARTY[1] + 0x178, 8), _pointer(0x21000001)))
        mutations.append(lambda reader: reader.payloads.__setitem__((PARTY[1] + 0x178, 8), _pointer(0x0000800000000000)))
        mutations.append(lambda reader: reader.payloads.__setitem__((COMPONENTS[1] + 0x10, 24), _pointer(0) + b"\x00" * 8 + _pointer(PARTY[1])))
        mutations.append(lambda reader: reader.payloads.__setitem__((COMPONENTS[1] + 0x10, 24), _pointer(CLASS + 1) + b"\x00" * 8 + _pointer(PARTY[1])))
        mutations.append(lambda reader: reader.payloads.__setitem__((COMPONENTS[1] + 0x10, 24), _pointer(CLASS) + b"\x00" * 8 + _pointer(0)))
        mutations.append(lambda reader: reader.payloads.__setitem__((COMPONENTS[1] + 0x10, 24), _pointer(CLASS) + b"\x00" * 8 + _pointer(PARTY[1] + 1)))

        for mutate in mutations:
            reader = self._reader()
            mutate(reader)
            result, session = self._observe(reader)
            try:
                self.assertNotEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
                self.assertNotIn((COMPONENTS[1] + CANDIDATE_OFFSET, 2), reader.calls)
                self._assert_no_values(result)
            finally:
                session.close()

    def test_duplicate_or_contradictory_component_and_class_identity_is_refused(self) -> None:
        component_is_party = self._reader()
        component_is_party.payloads[(PARTY[1] + 0x178, 8)] = _pointer(PARTY[1])
        component_is_party.payloads[(PARTY[1] + 0x10, 24)] = (
            _pointer(CLASS) + b"\x00" * 8 + _pointer(PARTY[1])
        )
        component_is_party.payloads[(PARTY[1] + CANDIDATE_OFFSET, 2)] = b"\x00\x00"

        class_is_component = self._reader()
        class_is_component.payloads[(COMPONENTS[1] + 0x10, 24)] = (
            _pointer(COMPONENTS[1]) + b"\x00" * 8 + _pointer(PARTY[1])
        )
        class_is_component.payloads[(COMPONENTS[1] + 0x18, 8)] = (
            (0x10003).to_bytes(4, "little") + b"\x00" * 4
        )

        class_is_party = self._reader()
        class_is_party.payloads[(COMPONENTS[1] + 0x10, 24)] = (
            _pointer(PARTY[2]) + b"\x00" * 8 + _pointer(PARTY[1])
        )
        class_is_party.payloads[(PARTY[2] + 0x18, 8)] = (
            (0x10003).to_bytes(4, "little") + b"\x00" * 4
        )

        for reader in (component_is_party, class_is_component, class_is_party):
            result, session = self._observe(reader)
            try:
                self.assertEqual(
                    result.reason,
                    InactiveComboSignalCandidateReason.COMPONENT_PROOF_FAILED,
                )
                self._assert_no_values(result)
            finally:
                session.close()

    def test_authoritative_evidence_changes_discard_both_values(self) -> None:
        mutations = []

        def active_change(reader: SyntheticReader) -> None:
            reader.overrides[(CONTROLLER + 0x148, 1, 2)] = _success(b"\x02")
            reader.overrides[(CONTROLLER + 0x138, 8, 2)] = _success(_pointer(PARTY[2]))
            reader.overrides[(CONTROLLER + 0x140, 8, 2)] = _success(_pointer(PARTY[2]))

        mutations.append(active_change)

        def party_order_change(reader: SyntheticReader) -> None:
            reader.overrides[(CONTROLLER + 0x158, 8, 2)] = _success(_pointer(PARTY[2]))
            reader.overrides[(CONTROLLER + 0x160, 8, 2)] = _success(_pointer(PARTY[1]))
            reader.payloads[(PARTY[2] + 0x178, 8)] = _pointer(COMPONENTS[2])
            reader.payloads[(COMPONENTS[2] + 0x10, 24)] = _pointer(CLASS) + b"\x00" * 8 + _pointer(PARTY[2])
            reader.payloads[(COMPONENTS[2] + CANDIDATE_OFFSET, 2)] = _signed_pair(-1, 1)

        mutations.append(party_order_change)

        def component_change(reader: SyntheticReader) -> None:
            second_component = 0x21003000
            reader.overrides[(PARTY[1] + 0x178, 8, 2)] = _success(_pointer(second_component))
            reader.payloads[(second_component + 0x10, 24)] = _pointer(CLASS) + b"\x00" * 8 + _pointer(PARTY[1])
            reader.payloads[(second_component + CANDIDATE_OFFSET, 2)] = _signed_pair(-1, 1)

        mutations.append(component_change)

        def component_fname_change(reader: SyntheticReader) -> None:
            reader.overrides[(COMPONENTS[1] + 0x10, 24, 2)] = _success(
                _pointer(CLASS) + b"changed!" + _pointer(PARTY[1])
            )

        mutations.append(component_fname_change)

        def class_pointer_change(reader: SyntheticReader) -> None:
            second_class = 0x22001000
            reader.overrides[(COMPONENTS[1] + 0x10, 24, 2)] = _success(
                _pointer(second_class) + b"\x00" * 8 + _pointer(PARTY[1])
            )
            reader.payloads[(second_class + 0x18, 8)] = (0x10003).to_bytes(4, "little") + b"\x00" * 4

        mutations.append(class_pointer_change)

        def fname_change(reader: SyntheticReader) -> None:
            second_index = 0x10004
            reader.overrides[(CLASS + 0x18, 8, 2)] = _success(second_index.to_bytes(4, "little") + b"\x00" * 4)
            second_offset = (second_index & 0xFFFF) * 2
            reader.payloads[(NAME_BLOCK + second_offset, 2)] = (len(EXPECTED) << 6).to_bytes(2, "little")
            reader.payloads[(NAME_BLOCK + second_offset + 2, len(EXPECTED))] = EXPECTED

        mutations.append(fname_change)
        mutations.append(
            lambda reader: reader.overrides.__setitem__(
                (NAME_BLOCK + 6, 2, 2),
                _success(((len(EXPECTED) << 6) | 4).to_bytes(2, "little")),
            )
        )
        mutations.append(
            lambda reader: reader.overrides.__setitem__(
                (COMPONENTS[1] + 0x10, 24, 2),
                _success(_pointer(CLASS) + b"\x00" * 8 + _pointer(PARTY[2])),
            )
        )

        for mutate in mutations:
            reader = self._reader(active_slot=1, selected_slot=2)
            mutate(reader)
            result, session = self._observe(reader)
            try:
                self.assertNotEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
                self._assert_no_values(result)
            finally:
                session.close()

    def test_candidate_a_b_and_both_changes_are_distinctly_refused(self) -> None:
        for second_pair in ((2, 1), (-1, 2), (2, 2)):
            reader = self._reader(candidate_a=-1, candidate_b=1)
            reader.overrides[(COMPONENTS[1] + CANDIDATE_OFFSET, 2, 2)] = _success(
                _signed_pair(*second_pair)
            )
            result, session = self._observe(reader)
            try:
                self.assertEqual(result.reason, InactiveComboSignalCandidateReason.CANDIDATES_CHANGED)
                self.assertEqual(result.proof_stability, ComboSampleStability.CHANGED)
                self._assert_no_values(result)
            finally:
                session.close()

    def test_every_read_position_partial_refused_and_backend_failure_is_sanitized(self) -> None:
        failures = (
            MemoryReadResult(MemoryReadState.ERROR, MemoryReadReason.PARTIAL_READ, "partial 0xDEADBEEF"),
            MemoryReadResult(MemoryReadState.REFUSED, MemoryReadReason.READ_TOO_LARGE, "refused 0xDEADBEEF"),
            MemoryReadResult(MemoryReadState.ERROR, MemoryReadReason.BACKEND_FAILURE, "native 0xDEADBEEF"),
        )
        for failure in failures:
            for call_number in range(1, 41):
                with self.subTest(reason=failure.reason, call=call_number):
                    reader = self._reader()
                    reader.call_overrides[call_number] = failure
                    result, session = self._observe(reader)
                    try:
                        self.assertNotEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
                        self._assert_no_values(result)
                        public_text = " ".join(
                            (result.status.value, result.reason.value, result.proof_stability.value)
                        )
                        self.assertNotIn("0x", public_text)
                        self.assertNotIn("DEADBEEF", public_text)
                    finally:
                        session.close()

    def test_fixed_failure_categories_distinguish_active_proof_and_candidate_reads(self) -> None:
        cases = (
            (
                1,
                MemoryReadResult(
                    MemoryReadState.ERROR,
                    MemoryReadReason.PARTIAL_READ,
                    "private partial",
                ),
                InactiveComboSignalCandidateReason.ACTIVE_PARTY_EVIDENCE_UNAVAILABLE,
            ),
            (
                12,
                MemoryReadResult(
                    MemoryReadState.ERROR,
                    MemoryReadReason.PARTIAL_READ,
                    "private partial",
                ),
                InactiveComboSignalCandidateReason.COMPONENT_PROOF_INCOMPLETE,
            ),
            (
                20,
                MemoryReadResult(
                    MemoryReadState.ERROR,
                    MemoryReadReason.PARTIAL_READ,
                    "private partial",
                ),
                InactiveComboSignalCandidateReason.CANDIDATE_READ_INCOMPLETE,
            ),
            (
                20,
                MemoryReadResult(
                    MemoryReadState.REFUSED,
                    MemoryReadReason.READ_TOO_LARGE,
                    "private refusal",
                ),
                InactiveComboSignalCandidateReason.CANDIDATE_READ_REFUSED,
            ),
            (
                20,
                MemoryReadResult(
                    MemoryReadState.ERROR,
                    MemoryReadReason.BACKEND_FAILURE,
                    "private backend error",
                ),
                InactiveComboSignalCandidateReason.BACKEND_FAILURE,
            ),
        )
        for call_number, failure, expected_reason in cases:
            reader = self._reader()
            reader.call_overrides[call_number] = failure
            result, session = self._observe(reader)
            try:
                self.assertEqual(result.reason, expected_reason)
                self._assert_no_values(result)
            finally:
                session.close()

    def test_arithmetic_overflow_and_unexpected_exception_are_sanitized(self) -> None:
        near_limit_component = 0x00007FFFFFFFFF00
        reader = self._reader(component=near_limit_component)
        result, session = self._observe(reader)
        try:
            self.assertEqual(result.reason, InactiveComboSignalCandidateReason.ARITHMETIC_INVALID)
            self._assert_no_values(result)
        finally:
            session.close()

        exploding = self._reader(); exploding.raise_at = 20
        result, session = self._observe(exploding)
        try:
            self.assertEqual(result.reason, InactiveComboSignalCandidateReason.UNEXPECTED_FAILURE)
            self._assert_no_values(result)
        finally:
            session.close()

    def test_pool_only_allocator_movement_is_accepted_under_existing_rule(self) -> None:
        reader = self._reader(candidate_a=-128, candidate_b=127)
        reader.overrides[(POOL + 0x8, 8, 2)] = _success(
            (3).to_bytes(4, "little") + (0x200).to_bytes(4, "little")
        )
        reader.payloads[(POOL + 0x10 + 3 * 8, 16)] = _pointer(0x24001000) + _pointer(0)
        result, session = self._observe(reader)
        try:
            self.assertEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
            self.assertEqual((result.candidate_a, result.candidate_b), (-128, 127))
            self.assertEqual(len(reader.calls), 40)
        finally:
            session.close()

    def test_exact_20_40_and_41_call_ceiling_including_pe_verification(self) -> None:
        reader = self._reader()
        result, session = self._observe(reader)
        try:
            self.assertEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
            self.assertEqual(len(reader.calls), 40)
            self.assertEqual(reader.calls[19], (COMPONENTS[1] + CANDIDATE_OFFSET, 2))
            self.assertEqual(reader.calls[39], (COMPONENTS[1] + CANDIDATE_OFFSET, 2))
        finally:
            session.close()

        reader = self._reader(); reader.payloads[(MODULE_BASE, 2)] = b"MZ"
        session = self._session()
        try:
            verification = verify_read_path(session, lambda _: reader)
            result = observe_inactive_combo_signal_candidates(
                session,
                verification,
                ActiveSlotObservationProfile.parse(self._active_raw()),
                ComboVerifierProfile.parse(self._combo_raw()),
                ComboSignalCandidateProfile.parse(self._signal_raw()),
                2,
                lambda _: reader,
            )
            self.assertEqual(verification.state, ReadPathVerificationState.VERIFIED)
            self.assertEqual(result.status, InactiveComboSignalCandidateStatus.OBSERVED)
            self.assertEqual(reader.calls[0], (MODULE_BASE, 2))
            self.assertEqual(len(reader.calls), 41)
        finally:
            session.close()

    def test_budget_refuses_before_sample_or_transaction_over_ceiling_call(self) -> None:
        from dragonsword_accessibility.memory import inactive_combo_signal_candidates as module

        reader = self._reader()
        original_proof = module._read_member_combo_component_proof

        def consume_twentieth_proof_read(*args: object) -> object:
            proof = original_proof(*args)
            budgeted_reader = args[0]
            assert hasattr(budgeted_reader, "read")
            budgeted_reader.read(MODULE_BASE + 0x100, 8)
            return proof

        session = self._session()
        try:
            with patch.object(
                module,
                "_read_member_combo_component_proof",
                consume_twentieth_proof_read,
            ):
                result = observe_inactive_combo_signal_candidates(
                    session,
                    self._verified(),
                    ActiveSlotObservationProfile.parse(self._active_raw()),
                    ComboVerifierProfile.parse(self._combo_raw()),
                    ComboSignalCandidateProfile.parse(self._signal_raw()),
                    2,
                    lambda _: reader,
                )
            self.assertEqual(result.reason, InactiveComboSignalCandidateReason.READ_CEILING)
            self.assertEqual(len(reader.calls), 20)
            self.assertNotIn((COMPONENTS[1] + CANDIDATE_OFFSET, 2), reader.calls)
        finally:
            session.close()

        transaction_reader = self._reader()
        budgeted = _BudgetedReader(
            transaction_reader, max_sample_reads=21, max_transaction_reads=40
        )
        budgeted.begin_sample()
        for _ in range(20):
            budgeted.read(MODULE_BASE + 0x100, 8)
        budgeted.begin_sample()
        for _ in range(20):
            budgeted.read(MODULE_BASE + 0x100, 8)
        with self.assertRaises(_VerifierStopped):
            budgeted.read(MODULE_BASE + 0x100, 8)
        self.assertEqual(len(transaction_reader.calls), 40)

    def test_result_ui_and_engine_event_are_sanitized_and_diagnostic_only(self) -> None:
        self.assertEqual(
            [field.name for field in fields(InactiveComboSignalCandidateResult)],
            [
                "status",
                "reason",
                "selected_party_slot",
                "proof_stability",
                "candidate_a",
                "candidate_b",
            ],
        )
        application = QApplication.instance() or QApplication([])
        reader = self._reader(candidate_a=-128, candidate_b=127)
        result, session = self._observe(reader)
        engine = CombatEngine(
            BuildValidationMemoryService(
                session,
                self._verified(),
                inactive_combo_signal_candidates=result,
            ),
            DisabledInputService(),
        )
        window = MainWindow(engine)
        try:
            window.show(); application.processEvents()
            text = window._inactive_combo_signal_candidates_value.text()
            active_component_text = window._combo_component_value.text()
            self.assertIn("Slot 2", text)
            self.assertIn("Candidate A: -128", text)
            self.assertIn("Candidate B: 127", text)
            self.assertIn("uninterpreted", text)
            self.assertIn("do not establish R/Tag Combo semantics", text)
            self.assertIn("component proof", text)
            self.assertNotIn("0x", text)
            self.assertIn("Not separately requested or inspected", active_component_text)
            self.assertIn("active component was not followed", active_component_text)
            self.assertNotIn("Confirmed internally", active_component_text)
            snapshot = engine.snapshot()
            self.assertFalse(snapshot.memory.state_available)
            self.assertFalse(snapshot.input_available)
            self.assertEqual(snapshot.allowed_inputs, ())
            self.assertIn("inactive party slot", snapshot.last_event)
            self.assertNotIn("SyntheticComboType", text + snapshot.last_event)
        finally:
            window.close(); application.processEvents()

    def test_failures_never_expose_partial_first_sample_values_or_private_details(self) -> None:
        reader = self._reader(candidate_a=-128, candidate_b=127)
        reader.overrides[(COMPONENTS[1] + CANDIDATE_OFFSET, 2, 2)] = MemoryReadResult(
            MemoryReadState.ERROR,
            MemoryReadReason.BACKEND_FAILURE,
            "native handle 0xDEADBEEF SyntheticComboType index 65539",
        )
        result, session = self._observe(reader)
        try:
            self._assert_no_values(result)
            public = repr(result)
            for secret in ("DEADBEEF", "SyntheticComboType", "65539", "-128", "127"):
                self.assertNotIn(secret, public)
        finally:
            session.close()

    def test_existing_3e_a_and_3e_b_budget_constants_remain_unchanged(self) -> None:
        from dragonsword_accessibility.memory import combo_component
        from dragonsword_accessibility.memory import combo_signal_candidates
        from dragonsword_accessibility.memory import inactive_combo_signal_candidates

        self.assertEqual(
            (combo_component._MAX_SAMPLE_READS, combo_component._MAX_TRANSACTION_READS),
            (19, 38),
        )
        self.assertEqual(
            (
                combo_signal_candidates._MAX_SAMPLE_READS,
                combo_signal_candidates._MAX_TRANSACTION_READS,
            ),
            (20, 40),
        )
        self.assertEqual(
            (
                inactive_combo_signal_candidates._MAX_SAMPLE_READS,
                inactive_combo_signal_candidates._MAX_TRANSACTION_READS,
            ),
            (20, 40),
        )


if __name__ == "__main__":
    unittest.main()
