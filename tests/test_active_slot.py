from __future__ import annotations

from dataclasses import fields
import os
from pathlib import Path
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.active_slot import (
    ActiveSlotObservationProfile,
    ObservationProfileFormatError,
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
    verify_read_path,
)
from dragonsword_accessibility.memory.reader import (
    MemoryReadReason,
    MemoryReadResult,
    MemoryReadState,
)
from dragonsword_accessibility.models import (
    ActiveSlotObservationResult,
    ActiveSlotObservationState,
    BuildValidationState,
    ReadPathVerificationState,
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


def _pointer(value: int) -> bytes:
    return value.to_bytes(8, "little", signed=False)


class SyntheticProcessBackend:
    def __init__(
        self, payloads: dict[tuple[int, int], bytes] | None = None
    ) -> None:
        self.handle = object()
        self.closed_handles: list[object] = []
        self.payloads = payloads or {}
        self.read_calls: list[tuple[object, int, int]] = []

    def read_process_memory(
        self, handle: object, address: int, length: int
    ) -> bytes:
        self.read_calls.append((handle, address, length))
        return self.payloads.get((address, length), b"")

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


class ActiveSlotObservationTests(unittest.TestCase):
    def _profile_raw(self, *, index_base: int = 0) -> dict[str, object]:
        return {
            "format_version": 1,
            "build_executable_sha256": BUILD_DIGEST,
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

    def _profile(self, *, index_base: int = 0) -> ActiveSlotObservationProfile:
        return ActiveSlotObservationProfile.parse(
            self._profile_raw(index_base=index_base)
        )

    def _session(
        self,
        *,
        accepted: bool = True,
        digest: str | None = BUILD_DIGEST,
        payloads: dict[tuple[int, int], bytes] | None = None,
    ) -> tuple[BuildValidationSession, SyntheticProcessBackend]:
        backend = SyntheticProcessBackend(payloads)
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

    def _verified(self, *, verified: bool = True) -> ReadPathVerificationResult:
        if verified:
            return ReadPathVerificationResult(
                ReadPathVerificationState.VERIFIED,
                ReadPathVerificationReason.PE_SIGNATURE_MATCH,
                "Synthetic read path verified.",
            )
        return ReadPathVerificationResult.not_requested()

    def _reader(
        self,
        *,
        slot: int = 1,
        index_base: int = 0,
        local_players_count: int = 1,
        pawn: int | None = None,
        acknowledged_pawn: int | None = None,
        party: tuple[int, int, int] = PARTY,
    ) -> SyntheticMemoryReader:
        active = party[slot - 1]
        pawn_value = active if pawn is None else pawn
        acknowledged_value = active if acknowledged_pawn is None else acknowledged_pawn
        current_index = slot - 1 + index_base
        payloads = {
            (MODULE_BASE + 0x100, 8): _pointer(WORLD),
            (WORLD + 0x120, 8): _pointer(GAME_INSTANCE),
            (GAME_INSTANCE + 0x128, 12): (
                _pointer(LOCAL_PLAYERS_DATA)
                + local_players_count.to_bytes(4, "little", signed=True)
            ),
            (LOCAL_PLAYERS_DATA, 8): _pointer(LOCAL_PLAYER),
            (LOCAL_PLAYER + 0x130, 8): _pointer(CONTROLLER),
            (CONTROLLER + 0x148, 1): bytes((current_index,)),
            (CONTROLLER + 0x138, 8): _pointer(pawn_value),
            (CONTROLLER + 0x140, 8): _pointer(acknowledged_value),
            (CONTROLLER + 0x150, 8): _pointer(party[0]),
            (CONTROLLER + 0x158, 8): _pointer(party[1]),
            (CONTROLLER + 0x160, 8): _pointer(party[2]),
        }
        return SyntheticMemoryReader(payloads)

    def _observe(
        self,
        reader: SyntheticMemoryReader,
        *,
        profile: ActiveSlotObservationProfile | None = None,
        session: BuildValidationSession | None = None,
        verification: ReadPathVerificationResult | None = None,
    ) -> tuple[ActiveSlotObservationResult, BuildValidationSession, SyntheticProcessBackend]:
        owned_session, backend = self._session() if session is None else (session, None)
        result = observe_active_slot(
            owned_session,
            verification or self._verified(),
            profile or self._profile(),
            lambda _: reader,
        )
        if backend is None:
            raise AssertionError("Tests using a supplied session must manage it directly.")
        return result, owned_session, backend

    def test_confirmed_slots_one_two_and_three(self) -> None:
        for slot in (1, 2, 3):
            with self.subTest(slot=slot):
                reader = self._reader(slot=slot)
                result, session, backend = self._observe(reader)
                try:
                    self.assertEqual(result.status, ActiveSlotObservationState.CONFIRMED)
                    self.assertEqual(result.active_slot, slot)
                    self.assertIn("zero-based", result.evidence)
                    self.assertEqual(len(reader.read_calls), 22)
                finally:
                    session.close()
                self.assertEqual(backend.closed_handles, [backend.handle])

    def test_one_based_index_semantics_can_be_explicitly_declared(self) -> None:
        reader = self._reader(slot=2, index_base=1)
        result, session, _ = self._observe(reader, profile=self._profile(index_base=1))
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.CONFIRMED)
            self.assertEqual(result.active_slot, 2)
            self.assertIn("one-based", result.evidence)
        finally:
            session.close()

    def test_production_reader_path_observes_once_and_closes_once(self) -> None:
        mapped_reader = self._reader(slot=2)
        payloads = dict(mapped_reader.payloads)
        payloads[(MODULE_BASE, 2)] = b"MZ"
        session, backend = self._session(payloads=payloads)
        try:
            verification = verify_read_path(session)
            result = observe_active_slot(session, verification, self._profile())
            self.assertEqual(verification.state, ReadPathVerificationState.VERIFIED)
            self.assertEqual(result.status, ActiveSlotObservationState.CONFIRMED)
            self.assertEqual(result.active_slot, 2)
            self.assertEqual(len(backend.read_calls), 23)
        finally:
            session.close()
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_null_required_pointers_are_unavailable(self) -> None:
        null_mutations = (
            ((MODULE_BASE + 0x100, 8), _pointer(0)),
            ((WORLD + 0x120, 8), _pointer(0)),
            (
                (GAME_INSTANCE + 0x128, 12),
                _pointer(0) + (1).to_bytes(4, "little", signed=True),
            ),
            ((LOCAL_PLAYERS_DATA, 8), _pointer(0)),
            ((LOCAL_PLAYER + 0x130, 8), _pointer(0)),
            ((CONTROLLER + 0x138, 8), _pointer(0)),
            ((CONTROLLER + 0x140, 8), _pointer(0)),
            ((CONTROLLER + 0x150, 8), _pointer(0)),
            ((CONTROLLER + 0x158, 8), _pointer(0)),
            ((CONTROLLER + 0x160, 8), _pointer(0)),
        )
        for key, payload in null_mutations:
            with self.subTest(key=key):
                reader = self._reader()
                reader.payloads[key] = payload
                result, session, _ = self._observe(reader)
                try:
                    self.assertEqual(
                        result.status, ActiveSlotObservationState.UNAVAILABLE
                    )
                    self.assertIsNone(result.active_slot)
                finally:
                    session.close()

    def test_duplicate_party_pointers_are_unavailable(self) -> None:
        party = (PARTY[0], PARTY[0], PARTY[2])
        reader = self._reader(party=party)
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.UNAVAILABLE)
            self.assertIn("distinct", result.reason)
        finally:
            session.close()

    def test_invalid_local_players_counts_are_unavailable(self) -> None:
        for count in (0, 5, -1):
            with self.subTest(count=count):
                reader = self._reader(local_players_count=count)
                result, session, _ = self._observe(reader)
                try:
                    self.assertEqual(
                        result.status, ActiveSlotObservationState.UNAVAILABLE
                    )
                    self.assertIn("LocalPlayers count", result.reason)
                finally:
                    session.close()

    def test_pawn_and_acknowledged_pawn_disagreement_is_unavailable(self) -> None:
        reader = self._reader(pawn=PARTY[0], acknowledged_pawn=PARTY[1])
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.UNAVAILABLE)
            self.assertIn("different party members", result.reason)
        finally:
            session.close()

    def test_party_mismatch_is_unavailable(self) -> None:
        outsider = 0x20008000
        reader = self._reader(pawn=outsider, acknowledged_pawn=outsider)
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.UNAVAILABLE)
            self.assertIn("unique party member", result.reason)
        finally:
            session.close()

    def test_current_pc_index_contradiction_is_unavailable(self) -> None:
        reader = self._reader(slot=1)
        reader.payloads[(CONTROLLER + 0x148, 1)] = bytes((2,))
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.UNAVAILABLE)
            self.assertIn("contradicts", result.reason)
        finally:
            session.close()

    def test_current_pc_index_outside_expected_range_is_unavailable(self) -> None:
        reader = self._reader(slot=1)
        reader.payloads[(CONTROLLER + 0x148, 1)] = bytes((255,))
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.UNAVAILABLE)
            self.assertIn("three-slot range", result.reason)
        finally:
            session.close()

    def test_transition_between_samples_is_unavailable(self) -> None:
        reader = self._reader(slot=1)
        reader.overrides[(CONTROLLER + 0x148, 2)] = MemoryReadResult(
            MemoryReadState.SUCCESS,
            MemoryReadReason.EXACT_READ,
            "Synthetic transition.",
            bytes((1,)),
        )
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.UNAVAILABLE)
            self.assertIn("changed", result.reason)
        finally:
            session.close()

    def test_partial_read_is_unavailable(self) -> None:
        reader = self._reader()
        reader.overrides[(WORLD + 0x120, 1)] = MemoryReadResult(
            MemoryReadState.ERROR,
            MemoryReadReason.PARTIAL_READ,
            "Synthetic partial read.",
            b"\x00",
        )
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.UNAVAILABLE)
            self.assertIn("incomplete", result.reason)
        finally:
            session.close()

    def test_backend_failure_is_typed_error(self) -> None:
        reader = self._reader()
        reader.overrides[(WORLD + 0x120, 1)] = MemoryReadResult(
            MemoryReadState.ERROR,
            MemoryReadReason.BACKEND_FAILURE,
            "Raw synthetic backend detail 0xDEADBEEF.",
        )
        result, session, _ = self._observe(reader)
        try:
            self.assertEqual(result.status, ActiveSlotObservationState.ERROR)
            self.assertNotIn("0x", result.reason)
            self.assertNotIn("DEADBEEF", result.reason)
        finally:
            session.close()

    def test_invalid_profile_fields_are_rejected_strictly(self) -> None:
        cases: list[dict[str, object]] = []
        unknown = self._profile_raw()
        unknown["combat_offset"] = "0x1234"
        cases.append(unknown)
        bad_base = self._profile_raw()
        bad_base["current_pc_index_base"] = 2
        cases.append(bad_base)
        float_base = self._profile_raw()
        float_base["current_pc_index_base"] = 0.0
        cases.append(float_base)
        boolean_version = self._profile_raw()
        boolean_version["format_version"] = True
        cases.append(boolean_version)
        bad_hex = self._profile_raw()
        bad_hex["gworld_rva"] = 1234
        cases.append(bad_hex)
        duplicate_offsets = self._profile_raw()
        offsets = duplicate_offsets["offsets"]
        assert isinstance(offsets, dict)
        offsets["controller_second_pc"] = offsets["controller_first_pc"]
        cases.append(duplicate_offsets)

        for raw in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ObservationProfileFormatError):
                    ActiveSlotObservationProfile.parse(raw)

    def test_unvalidated_build_refuses_without_reader_use(self) -> None:
        session, backend = self._session(accepted=False)
        factory_calls: list[object] = []
        try:
            result = observe_active_slot(
                session,
                self._verified(),
                self._profile(),
                lambda value: factory_calls.append(value),
            )
            self.assertEqual(result.status, ActiveSlotObservationState.REFUSED)
            self.assertEqual(factory_calls, [])
        finally:
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_unverified_read_path_refuses_without_gameplay_reads(self) -> None:
        session, backend = self._session()
        factory_calls: list[object] = []
        try:
            result = observe_active_slot(
                session,
                self._verified(verified=False),
                self._profile(),
                lambda value: factory_calls.append(value),
            )
            self.assertEqual(result.status, ActiveSlotObservationState.REFUSED)
            self.assertEqual(factory_calls, [])
        finally:
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_observation_profile_must_match_validated_build(self) -> None:
        session, backend = self._session(digest="b" * 64)
        factory_calls: list[object] = []
        try:
            result = observe_active_slot(
                session,
                self._verified(),
                self._profile(),
                lambda value: factory_calls.append(value),
            )
            self.assertEqual(result.status, ActiveSlotObservationState.REFUSED)
            self.assertEqual(factory_calls, [])
        finally:
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_result_ui_and_events_never_expose_raw_addresses(self) -> None:
        application = QApplication.instance() or QApplication([])
        reader = self._reader(slot=3)
        result, session, backend = self._observe(reader)
        self.assertEqual(
            [field.name for field in fields(result)],
            ["status", "active_slot", "evidence", "reason"],
        )
        engine = CombatEngine(
            BuildValidationMemoryService(session, self._verified(), result),
            DisabledInputService(),
        )
        window = MainWindow(engine)
        try:
            window.show()
            application.processEvents()
            snapshot = engine.snapshot()
            combined = " ".join(
                (
                    result.evidence,
                    result.reason,
                    window._active_slot_value.text(),
                    snapshot.last_event,
                )
            )
            self.assertIn("Confirmed — Slot 3", window._active_slot_value.text())
            self.assertFalse(snapshot.memory.state_available)
            self.assertFalse(snapshot.input_available)
            self.assertNotIn("0x", combined)
            for value in (WORLD, GAME_INSTANCE, LOCAL_PLAYER, CONTROLLER, *PARTY):
                self.assertNotIn(str(value), combined)
        finally:
            window.close()
            application.processEvents()
        self.assertEqual(backend.closed_handles, [backend.handle])


if __name__ == "__main__":
    unittest.main()
