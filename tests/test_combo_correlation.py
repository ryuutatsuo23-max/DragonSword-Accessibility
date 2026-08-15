from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.app import build_engine, parse_args
from tests.test_observation_lease_wiring import build_leased_engine
from dragonsword_accessibility.memory.build_validation import (
    BuildValidationResult,
    BuildValidationSession,
    ValidationReason,
)
from dragonsword_accessibility.memory.combo_correlation import (
    ComboCorrelationProfile,
    ComboCorrelationProfileErrorReason,
    ComboCorrelationProfileFormatError,
    match_combo_correlation,
)
from dragonsword_accessibility.memory import (
    combo_component,
    combo_signal_candidates,
    inactive_combo_signal_candidates,
)
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationReason,
    ReadPathVerificationResult,
)
from dragonsword_accessibility.models import (
    AutomationState,
    BuildValidationState,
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
    ReadPathVerificationState,
)
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.ui.main_window import MainWindow


def declared_build() -> SimpleNamespace:
    return SimpleNamespace(executable_sha256=DIGEST)


def declared_profile() -> SimpleNamespace:
    return SimpleNamespace(build_executable_sha256=DIGEST)


DIGEST = "a" * 64


class ComboCorrelationProfileTests(unittest.TestCase):
    def _raw(self) -> dict[str, object]:
        return {
            "format_version": 1,
            "executable_sha256": DIGEST,
            "active_component_pairs": [[-1, -1], [0, 0], [2, 2]],
            "selected_inactive_pairs": [[-1, -1], [0, 0], [3, 3]],
        }

    def test_valid_profile_is_normalized_and_scope_catalogs_stay_separate(self) -> None:
        raw = self._raw()
        raw["executable_sha256"] = DIGEST.upper()
        profile = ComboCorrelationProfile.parse(raw)

        self.assertEqual(profile.executable_sha256, DIGEST)
        self.assertEqual(
            profile.active_component_pairs,
            frozenset({(-1, -1), (0, 0), (2, 2)}),
        )
        self.assertEqual(
            profile.selected_inactive_pairs,
            frozenset({(-1, -1), (0, 0), (3, 3)}),
        )
        self.assertIsInstance(profile.active_component_pairs, frozenset)
        self.assertEqual(
            set(profile.__dataclass_fields__),
            {
                "format_version",
                "executable_sha256",
                "active_component_pairs",
                "selected_inactive_pairs",
            },
        )
        with self.assertRaises(AttributeError):
            profile.executable_sha256 = "b" * 64  # type: ignore[misc]

    def test_same_pair_may_appear_once_in_each_immutable_scope(self) -> None:
        raw = self._raw()
        raw["active_component_pairs"] = [[-128, 127]]
        raw["selected_inactive_pairs"] = [[-128, 127]]

        profile = ComboCorrelationProfile.parse(raw)

        self.assertEqual(profile.active_component_pairs, frozenset({(-128, 127)}))
        self.assertEqual(profile.selected_inactive_pairs, frozenset({(-128, 127)}))

    def test_load_rejects_duplicate_json_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "correlation.json"
            path.write_text(
                '{"format_version":1,"format_version":1,'
                f'"executable_sha256":"{DIGEST}",'
                '"active_component_pairs":[],"selected_inactive_pairs":[]}',
                encoding="utf-8",
            )
            with self.assertRaises(ComboCorrelationProfileFormatError) as caught:
                ComboCorrelationProfile.load(path)
        self.assertIs(
            caught.exception.reason,
            ComboCorrelationProfileErrorReason.DUPLICATE_FIELD,
        )

    def test_strict_parser_rejects_bad_shapes_and_values_categorically(self) -> None:
        cases: list[tuple[dict[str, object], ComboCorrelationProfileErrorReason]] = []

        unknown = self._raw()
        unknown["label"] = "not allowed"
        cases.append((unknown, ComboCorrelationProfileErrorReason.UNKNOWN_FIELD))

        missing = self._raw()
        del missing["selected_inactive_pairs"]
        cases.append((missing, ComboCorrelationProfileErrorReason.MISSING_FIELD))

        version = self._raw()
        version["format_version"] = 2
        cases.append((version, ComboCorrelationProfileErrorReason.UNSUPPORTED_VERSION))

        boolean_version = self._raw()
        boolean_version["format_version"] = True
        cases.append((boolean_version, ComboCorrelationProfileErrorReason.MALFORMED))

        for bad_version in ("1", 1.0, None):
            typed_version = self._raw()
            typed_version["format_version"] = bad_version
            cases.append((typed_version, ComboCorrelationProfileErrorReason.MALFORMED))

        for bad_digest in (None, 1, "a" * 63, "a" * 65, "g" * 64):
            digest = self._raw()
            digest["executable_sha256"] = bad_digest
            cases.append((digest, ComboCorrelationProfileErrorReason.MALFORMED))

        non_list = self._raw()
        non_list["active_component_pairs"] = "0,0"
        cases.append((non_list, ComboCorrelationProfileErrorReason.MALFORMED))

        short_pair = self._raw()
        short_pair["active_component_pairs"] = [[0]]
        cases.append((short_pair, ComboCorrelationProfileErrorReason.MALFORMED))

        long_pair = self._raw()
        long_pair["active_component_pairs"] = [[0, 0, 0]]
        cases.append((long_pair, ComboCorrelationProfileErrorReason.MALFORMED))

        non_list_pair = self._raw()
        non_list_pair["active_component_pairs"] = [(0, 0)]
        cases.append((non_list_pair, ComboCorrelationProfileErrorReason.MALFORMED))

        boolean = self._raw()
        boolean["active_component_pairs"] = [[True, 0]]
        cases.append((boolean, ComboCorrelationProfileErrorReason.MALFORMED))

        out_of_range = self._raw()
        out_of_range["active_component_pairs"] = [[-129, 0]]
        cases.append((out_of_range, ComboCorrelationProfileErrorReason.RANGE_INVALID))

        high_out_of_range = self._raw()
        high_out_of_range["selected_inactive_pairs"] = [[0, 128]]
        cases.append((high_out_of_range, ComboCorrelationProfileErrorReason.RANGE_INVALID))

        duplicate = self._raw()
        duplicate["active_component_pairs"] = [[0, 0], [0, 0]]
        cases.append((duplicate, ComboCorrelationProfileErrorReason.DUPLICATE_PAIR))

        inactive_duplicate = self._raw()
        inactive_duplicate["selected_inactive_pairs"] = [[0, 0], [0, 0]]
        cases.append((inactive_duplicate, ComboCorrelationProfileErrorReason.DUPLICATE_PAIR))

        for scope in ("active_component_pairs", "selected_inactive_pairs"):
            empty = self._raw()
            empty[scope] = []
            cases.append((empty, ComboCorrelationProfileErrorReason.MALFORMED))

        for raw, reason in cases:
            with self.subTest(reason=reason, raw=raw):
                with self.assertRaises(ComboCorrelationProfileFormatError) as caught:
                    ComboCorrelationProfile.parse(raw)
                self.assertIs(caught.exception.reason, reason)

    def test_parser_rejects_every_semantic_or_geometry_field(self) -> None:
        for field in (
            "label", "meaning", "count", "hero", "slot", "prompt", "key",
            "offset", "geometry",
        ):
            raw = self._raw()
            raw[field] = "forbidden"
            with self.subTest(field=field):
                with self.assertRaises(ComboCorrelationProfileFormatError) as caught:
                    ComboCorrelationProfile.parse(raw)
                self.assertIs(
                    caught.exception.reason,
                    ComboCorrelationProfileErrorReason.UNKNOWN_FIELD,
                )

    def test_catalog_has_no_arbitrary_size_cap(self) -> None:
        raw = self._raw()
        raw["active_component_pairs"] = [
            [index // 256 - 128, index % 256 - 128]
            for index in range(257)
        ]

        profile = ComboCorrelationProfile.parse(raw)

        self.assertEqual(len(profile.active_component_pairs), 257)

    def test_unavailable_and_malformed_files_are_fixed_categories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            with self.assertRaises(ComboCorrelationProfileFormatError) as caught:
                ComboCorrelationProfile.load(missing)
            self.assertIs(
                caught.exception.reason,
                ComboCorrelationProfileErrorReason.UNAVAILABLE,
            )

            malformed = Path(directory) / "bad.json"
            malformed.write_text("[", encoding="utf-8")
            with self.assertRaises(ComboCorrelationProfileFormatError) as caught:
                ComboCorrelationProfile.load(malformed)
            self.assertIs(
                caught.exception.reason,
                ComboCorrelationProfileErrorReason.MALFORMED,
            )


class ComboCorrelationMatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.profile = ComboCorrelationProfile.parse({
            "format_version": 1,
            "executable_sha256": DIGEST,
            "active_component_pairs": [[0, 0]],
            "selected_inactive_pairs": [[3, 3]],
        })

    @staticmethod
    def _active(a: int = 0, b: int = 0) -> ComboSignalCandidateResult:
        return ComboSignalCandidateResult(
            ComboSignalCandidateStatus.OBSERVED,
            ComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
            ComboSampleStability.STABLE,
            a,
            b,
        )

    @staticmethod
    def _inactive(a: int = 3, b: int = 3) -> InactiveComboSignalCandidateResult:
        return InactiveComboSignalCandidateResult(
            InactiveComboSignalCandidateStatus.OBSERVED,
            InactiveComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
            2,
            ComboSampleStability.STABLE,
            a,
            b,
        )

    def test_active_scope_reports_membership_only(self) -> None:
        result = match_combo_correlation(
            DIGEST,
            self.profile,
            active_candidates=self._active(),
        )

        self.assertEqual(
            result,
            result.__class__(
                ComboCorrelationStatus.MATCHED,
                ComboCorrelationReason.STABLE_PAIR_IN_CATALOG,
                ComboCorrelationScope.ACTIVE_COMPONENT,
            ),
        )
        self.assertEqual(
            set(result.__dataclass_fields__),
            {"status", "reason", "scope"},
        )

    def test_every_known_pair_matches_only_its_scope(self) -> None:
        profile = ComboCorrelationProfile.parse({
            "format_version": 1,
            "executable_sha256": DIGEST,
            "active_component_pairs": [[-128, 127], [0, 0], [3, 3]],
            "selected_inactive_pairs": [[-128, 127], [2, 2], [4, -4]],
        })
        for pair in profile.active_component_pairs:
            with self.subTest(scope="active", pair=pair):
                result = match_combo_correlation(
                    DIGEST, profile, active_candidates=self._active(*pair)
                )
                self.assertIs(result.status, ComboCorrelationStatus.MATCHED)
        for pair in profile.selected_inactive_pairs:
            with self.subTest(scope="inactive", pair=pair):
                result = match_combo_correlation(
                    DIGEST, profile, inactive_candidates=self._inactive(*pair)
                )
                self.assertIs(result.status, ComboCorrelationStatus.MATCHED)

        for active_pair, inactive_pair in (((2, 2), (3, 3)), ((9, -9), (9, -9))):
            with self.subTest(active_pair=active_pair, inactive_pair=inactive_pair):
                self.assertIs(
                    match_combo_correlation(
                        DIGEST, profile, active_candidates=self._active(*active_pair)
                    ).status,
                    ComboCorrelationStatus.NOT_MATCHED,
                )
                self.assertIs(
                    match_combo_correlation(
                        DIGEST, profile, inactive_candidates=self._inactive(*inactive_pair)
                    ).status,
                    ComboCorrelationStatus.NOT_MATCHED,
                )

    def test_matcher_module_has_no_process_reader_or_input_dependency(self) -> None:
        source = (
            Path("src/dragonsword_accessibility/memory/combo_correlation.py")
            .read_text(encoding="utf-8")
        )
        for prohibited in (
            "ReadProcessMemory",
            "MemoryReader",
            "ValidatedProcessMemoryReader",
            "services.input",
            "services.global_hotkeys",
        ):
            with self.subTest(prohibited=prohibited):
                self.assertNotIn(prohibited, source)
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

    def test_catalogs_are_matched_only_in_their_observation_scope(self) -> None:
        active = match_combo_correlation(
            DIGEST,
            self.profile,
            active_candidates=self._active(3, 3),
        )
        inactive = match_combo_correlation(
            DIGEST,
            self.profile,
            inactive_candidates=self._inactive(),
        )

        self.assertIs(active.status, ComboCorrelationStatus.NOT_MATCHED)
        self.assertIs(active.scope, ComboCorrelationScope.ACTIVE_COMPONENT)
        self.assertIs(inactive.status, ComboCorrelationStatus.MATCHED)
        self.assertIs(inactive.scope, ComboCorrelationScope.SELECTED_INACTIVE)
        self.assertIs(
            match_combo_correlation(
                DIGEST,
                self.profile,
                inactive_candidates=self._inactive(2, 2),
            ).status,
            ComboCorrelationStatus.NOT_MATCHED,
        )
        different_slot = InactiveComboSignalCandidateResult(
            InactiveComboSignalCandidateStatus.OBSERVED,
            InactiveComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
            1,
            ComboSampleStability.STABLE,
            3,
            3,
        )
        self.assertIs(
            match_combo_correlation(
                DIGEST, self.profile, inactive_candidates=different_slot
            ).status,
            ComboCorrelationStatus.MATCHED,
        )

    def test_build_mismatch_and_ambiguous_scope_fail_closed(self) -> None:
        mismatch = match_combo_correlation(
            "b" * 64,
            self.profile,
            active_candidates=self._active(),
        )
        neither = match_combo_correlation(DIGEST, self.profile)
        both = match_combo_correlation(
            DIGEST,
            self.profile,
            active_candidates=self._active(),
            inactive_candidates=self._inactive(),
        )
        unvalidated = match_combo_correlation(
            None,
            self.profile,
            active_candidates=self._active(),
        )

        self.assertEqual(
            (mismatch.status, mismatch.reason),
            (
                ComboCorrelationStatus.REFUSED,
                ComboCorrelationReason.PROFILE_BUILD_MISMATCH,
            ),
        )
        self.assertIs(mismatch.scope, ComboCorrelationScope.NOT_OBSERVED)
        for result in (neither, both):
            self.assertEqual(
                (result.status, result.reason),
                (
                    ComboCorrelationStatus.REFUSED,
                    ComboCorrelationReason.EXACTLY_ONE_SCOPE_REQUIRED,
                ),
            )
        self.assertEqual(
            (unvalidated.status, unvalidated.reason),
            (
                ComboCorrelationStatus.REFUSED,
                ComboCorrelationReason.BUILD_NOT_VALIDATED,
            ),
        )

    def test_incomplete_or_missing_pair_is_unavailable_and_never_matches(self) -> None:
        incomplete = ComboSignalCandidateResult(
            ComboSignalCandidateStatus.UNAVAILABLE,
            ComboSignalCandidateReason.CANDIDATE_READ_INCOMPLETE,
            ComboSampleStability.NOT_OBSERVED,
            None,
            None,
        )
        malformed = self._active(128, 0)

        for candidates in (incomplete, malformed):
            with self.subTest(candidates=candidates):
                result = match_combo_correlation(
                    DIGEST,
                    self.profile,
                    active_candidates=candidates,
                )
                self.assertEqual(
                    (result.status, result.reason, result.scope),
                    (
                        ComboCorrelationStatus.UNAVAILABLE,
                        ComboCorrelationReason.STABLE_PAIR_UNAVAILABLE,
                        ComboCorrelationScope.ACTIVE_COMPONENT,
                    ),
                )

    def test_changed_refused_error_and_invalid_success_map_without_raw_values(self) -> None:
        active_changed_reasons = (
            ComboSignalCandidateReason.AUTHORITATIVE_EVIDENCE_CHANGED,
            ComboSignalCandidateReason.CANDIDATES_CHANGED,
        )
        for reason in active_changed_reasons:
            candidates = ComboSignalCandidateResult(
                ComboSignalCandidateStatus.UNAVAILABLE,
                reason,
                ComboSampleStability.CHANGED,
                None,
                None,
            )
            with self.subTest(scope="active", reason=reason):
                result = match_combo_correlation(
                    DIGEST, self.profile, active_candidates=candidates
                )
                self.assertEqual(
                    (result.status, result.scope),
                    (ComboCorrelationStatus.CHANGED, ComboCorrelationScope.ACTIVE_COMPONENT),
                )

        for reason in (
            InactiveComboSignalCandidateReason.SELECTED_EVIDENCE_CHANGED,
            InactiveComboSignalCandidateReason.CANDIDATES_CHANGED,
        ):
            candidates = InactiveComboSignalCandidateResult(
                InactiveComboSignalCandidateStatus.UNAVAILABLE,
                reason,
                None,
                ComboSampleStability.CHANGED,
                None,
                None,
            )
            with self.subTest(scope="inactive", reason=reason):
                result = match_combo_correlation(
                    DIGEST, self.profile, inactive_candidates=candidates
                )
                self.assertEqual(
                    (result.status, result.scope),
                    (ComboCorrelationStatus.CHANGED, ComboCorrelationScope.SELECTED_INACTIVE),
                )

        refused = ComboSignalCandidateResult.refused_prerequisite()
        error = ComboSignalCandidateResult(
            ComboSignalCandidateStatus.ERROR,
            ComboSignalCandidateReason.BACKEND_FAILURE,
            ComboSampleStability.NOT_OBSERVED,
            None,
            None,
        )
        invalid_success = ComboSignalCandidateResult(
            ComboSignalCandidateStatus.OBSERVED,
            ComboSignalCandidateReason.CANDIDATES_CHANGED,
            ComboSampleStability.STABLE,
            0,
            0,
        )
        self.assertEqual(
            match_combo_correlation(
                DIGEST, self.profile, active_candidates=refused
            ),
            ComboCorrelationResult.refused(ComboCorrelationReason.OBSERVATION_REFUSED),
        )
        self.assertEqual(
            match_combo_correlation(DIGEST, self.profile, active_candidates=error),
            ComboCorrelationResult.error(),
        )
        self.assertIs(
            match_combo_correlation(
                DIGEST, self.profile, active_candidates=invalid_success
            ).status,
            ComboCorrelationStatus.CHANGED,
        )

    def test_wrong_upstream_result_type_fails_closed_without_scope(self) -> None:
        result = match_combo_correlation(
            DIGEST,
            self.profile,
            active_candidates=self._inactive(),  # type: ignore[arg-type]
        )

        self.assertEqual(result, ComboCorrelationResult.error())


class ComboCorrelationIntegrationTests(unittest.TestCase):
    def test_cli_requires_explicit_profile_and_one_immediate_scope(self) -> None:
        common = [
            "--build-profile", "build.json",
            "--verify-read-path",
            "--observation-profile", "active.json",
            "--combo-verifier-profile", "combo.json",
            "--combo-signal-candidate-profile", "signal.json",
        ]
        with self.assertRaises(SystemExit):
            parse_args(["--match-combo-correlation"])
        with self.assertRaises(SystemExit):
            parse_args(["--combo-correlation-profile", "catalog.json"])
        with self.assertRaises(SystemExit):
            parse_args(common + [
                "--combo-correlation-profile", "catalog.json",
                "--match-combo-correlation",
            ])

        active = parse_args(common + [
            "--observe-combo-signal-candidates",
            "--combo-correlation-profile", "catalog.json",
            "--match-combo-correlation",
        ])
        self.assertTrue(active.match_combo_correlation)

        inactive = parse_args(common + [
            "--observe-inactive-combo-signal-candidates",
            "--inactive-party-slot", "2",
            "--combo-correlation-profile", "catalog.json",
            "--match-combo-correlation",
        ])
        self.assertTrue(inactive.match_combo_correlation)

        active_command = common + [
            "--observe-combo-signal-candidates",
            "--combo-correlation-profile", "catalog.json",
            "--match-combo-correlation",
        ]
        conflicts = (
            ["--observe-active-slot"],
            ["--observe-target-lock", "--target-observation-profile", "target.json"],
            ["--verify-active-combo-component"],
            ["--observe-inactive-combo-signal-candidates", "--inactive-party-slot", "2"],
            ["--arm-inactive-combo-signal-candidates", "--inactive-party-slot", "2"],
            ["--arm-inactive-combo-signal-candidates", "--inactive-party-slot", "2",
             "--global-observation-hotkey"],
            ["--global-observation-hotkey"],
            ["--smoke-test"],
        )
        for conflict in conflicts:
            with self.subTest(conflict=conflict), self.assertRaises(SystemExit):
                parse_args(active_command + conflict)

    def test_engine_snapshot_and_ui_publish_category_but_discard_raw_pair(self) -> None:
        session = BuildValidationSession(BuildValidationResult(
            state=BuildValidationState.VALIDATED,
            reason=ValidationReason.EXACT_MATCH,
            detail="synthetic",
            build_label=r"private C:\game\path",
            executable_sha256=DIGEST,
        ))
        observed = ComboSignalCandidateResult(
            ComboSignalCandidateStatus.OBSERVED,
            ComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
            ComboSampleStability.STABLE,
            0,
            0,
        )
        profile = ComboCorrelationProfile.parse({
            "format_version": 1,
            "executable_sha256": DIGEST,
            "active_component_pairs": [[0, 0]],
            "selected_inactive_pairs": [[-1, -1]],
        })

        with (
            patch(
                "dragonsword_accessibility.app.BuildProfile.load",
                return_value=declared_build(),
            ),
            patch("dragonsword_accessibility.app.validate_build", return_value=session),
            patch(
                "dragonsword_accessibility.app.verify_read_path",
                return_value=ReadPathVerificationResult(
                    ReadPathVerificationState.VERIFIED,
                    ReadPathVerificationReason.PE_SIGNATURE_MATCH,
                    "synthetic",
                ),
            ),
            patch(
                "dragonsword_accessibility.app.ActiveSlotObservationProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboVerifierProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboSignalCandidateProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboCorrelationProfile.load",
                return_value=profile,
            ),
            patch(
                "dragonsword_accessibility.app.observe_combo_signal_candidates",
                return_value=observed,
            ),
        ):
            engine = build_leased_engine(
                Path("build.json"),
                verify_read_path_requested=True,
                observation_profile=Path("active.json"),
                combo_verifier_profile=Path("combo.json"),
                combo_signal_candidate_profile=Path("signal.json"),
                observe_combo_signal_candidates_requested=True,
                combo_correlation_profile=Path("catalog.json"),
                match_combo_correlation_requested=True,
                locator=object(),
                handle_backend=object(),
            )

        snapshot = engine.snapshot()
        self.assertIs(
            snapshot.memory.combo_correlation.status,
            ComboCorrelationStatus.MATCHED,
        )
        self.assertIs(
            snapshot.memory.combo_signal_candidates.status,
            ComboSignalCandidateStatus.NOT_REQUESTED,
        )
        self.assertIs(
            snapshot.memory.inactive_combo_signal_candidates.status,
            InactiveComboSignalCandidateStatus.NOT_REQUESTED,
        )
        self.assertFalse(snapshot.memory.state_available)
        self.assertIs(snapshot.automation, AutomationState.UNAVAILABLE)
        self.assertFalse(snapshot.input_available)
        self.assertEqual(snapshot.allowed_inputs, ())
        self.assertNotIn(r"C:\game\path", snapshot.memory.build_label)
        self.assertNotIn(DIGEST, snapshot.memory.read_path_detail)
        self.assertNotIn("candidate_a", snapshot.__dataclass_fields__)
        self.assertNotIn("selected_party_slot", snapshot.__dataclass_fields__)

        application = QApplication.instance() or QApplication([])
        window = MainWindow(engine)
        try:
            self.assertIn("Matched", window._combo_correlation_value.text())
            self.assertIn("Withheld", window._combo_signal_candidates_value.text())
            combined = " ".join((
                window._combo_correlation_value.text(),
                window._combo_signal_candidates_value.text(),
                window._inactive_combo_signal_candidates_value.text(),
            ))
            self.assertNotIn("Candidate A", combined)
            self.assertNotIn("Candidate B", combined)
            self.assertNotIn("Slot 2", combined)
            self.assertIn(
                "matched one previously observed somewhere in this exact-build scope",
                combined,
            )
        finally:
            window.close()
            application.processEvents()

    def test_invalid_or_wrong_catalog_stops_before_pe_and_candidate_reads(self) -> None:
        session = BuildValidationSession(BuildValidationResult(
            state=BuildValidationState.VALIDATED,
            reason=ValidationReason.EXACT_MATCH,
            detail="synthetic",
            build_label="Synthetic exact build",
            executable_sha256=DIGEST,
        ))
        mismatched = ComboCorrelationProfile.parse({
            "format_version": 1,
            "executable_sha256": "b" * 64,
            "active_component_pairs": [[0, 0]],
            "selected_inactive_pairs": [[3, 3]],
        })
        scenarios = (
            (ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.UNAVAILABLE
            ), ComboCorrelationReason.PROFILE_INVALID),
            (ComboCorrelationProfileFormatError(
                ComboCorrelationProfileErrorReason.MALFORMED
            ), ComboCorrelationReason.PROFILE_INVALID),
            (mismatched, ComboCorrelationReason.PROFILE_BUILD_MISMATCH),
        )

        for loaded, expected_reason in scenarios:
            with self.subTest(expected_reason=expected_reason):
                with (
                    patch(
                        "dragonsword_accessibility.app.BuildProfile.load",
                        return_value=declared_build(),
                    ),
                    patch(
                        "dragonsword_accessibility.app.ActiveSlotObservationProfile.load",
                        return_value=declared_profile(),
                    ),
                    patch(
                        "dragonsword_accessibility.app.ComboVerifierProfile.load",
                        return_value=declared_profile(),
                    ),
                    patch(
                        "dragonsword_accessibility.app.ComboSignalCandidateProfile.load",
                        return_value=declared_profile(),
                    ),
                    patch(
                        "dragonsword_accessibility.app.validate_build",
                        return_value=session,
                    ),
                    patch(
                        "dragonsword_accessibility.app.verify_read_path"
                    ) as verify,
                    patch(
                        "dragonsword_accessibility.app.observe_combo_signal_candidates"
                    ) as observe,
                    patch(
                        "dragonsword_accessibility.app.ComboCorrelationProfile.load",
                        side_effect=(
                            loaded if isinstance(loaded, Exception) else None
                        ),
                        return_value=(
                            None if isinstance(loaded, Exception) else loaded
                        ),
                    ),
                ):
                    with self.assertRaises(RuntimeError):
                        build_leased_engine(
                            Path("build.json"),
                            verify_read_path_requested=True,
                            observation_profile=Path("active.json"),
                            combo_verifier_profile=Path("combo.json"),
                            combo_signal_candidate_profile=Path("signal.json"),
                            observe_combo_signal_candidates_requested=True,
                            combo_correlation_profile=Path("catalog.json"),
                            match_combo_correlation_requested=True,
                            locator=object(),
                            handle_backend=object(),
                        )

                verify.assert_not_called()
                observe.assert_not_called()

    def test_build_or_read_path_error_maps_to_error_without_scope(self) -> None:
        profile = ComboCorrelationProfile.parse({
            "format_version": 1,
            "executable_sha256": DIGEST,
            "active_component_pairs": [[0, 0]],
            "selected_inactive_pairs": [[3, 3]],
        })
        scenarios = (
            (
                BuildValidationSession(BuildValidationResult(
                    state=BuildValidationState.ERROR,
                    reason=ValidationReason.UNEXPECTED_FAILURE,
                    detail="private build failure",
                )),
                ReadPathVerificationResult.not_requested(),
            ),
            (
                BuildValidationSession(BuildValidationResult(
                    state=BuildValidationState.VALIDATED,
                    reason=ValidationReason.EXACT_MATCH,
                    detail="synthetic",
                    executable_sha256=DIGEST,
                )),
                ReadPathVerificationResult(
                    ReadPathVerificationState.ERROR,
                    ReadPathVerificationReason.UNEXPECTED_FAILURE,
                    "private read failure",
                ),
            ),
        )
        for session, verification in scenarios:
            with self.subTest(state=session.result.state):
                with (
                    patch(
                        "dragonsword_accessibility.app.BuildProfile.load",
                        return_value=declared_build(),
                    ),
                    patch(
                        "dragonsword_accessibility.app.ActiveSlotObservationProfile.load",
                        return_value=declared_profile(),
                    ),
                    patch(
                        "dragonsword_accessibility.app.ComboVerifierProfile.load",
                        return_value=declared_profile(),
                    ),
                    patch(
                        "dragonsword_accessibility.app.ComboSignalCandidateProfile.load",
                        return_value=declared_profile(),
                    ),
                    patch(
                        "dragonsword_accessibility.app.validate_build",
                        return_value=session,
                    ),
                    patch(
                        "dragonsword_accessibility.app.verify_read_path",
                        return_value=verification,
                    ),
                    patch(
                        "dragonsword_accessibility.app.ComboCorrelationProfile.load",
                        return_value=profile,
                    ),
                ):
                    engine = build_leased_engine(
                        Path("build.json"),
                        verify_read_path_requested=True,
                        observation_profile=Path("active.json"),
                        combo_verifier_profile=Path("combo.json"),
                        combo_signal_candidate_profile=Path("signal.json"),
                        observe_combo_signal_candidates_requested=True,
                        combo_correlation_profile=Path("catalog.json"),
                        match_combo_correlation_requested=True,
                        locator=object(),
                        handle_backend=object(),
                    )
                self.assertEqual(
                    engine.snapshot().memory.combo_correlation,
                    ComboCorrelationResult.error(),
                )
                engine.shutdown()

    def test_inactive_categorical_transaction_erases_pair_and_selected_slot(self) -> None:
        session = BuildValidationSession(BuildValidationResult(
            state=BuildValidationState.VALIDATED,
            reason=ValidationReason.EXACT_MATCH,
            detail="synthetic",
            executable_sha256=DIGEST,
        ))
        observed = InactiveComboSignalCandidateResult(
            InactiveComboSignalCandidateStatus.OBSERVED,
            InactiveComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
            2,
            ComboSampleStability.STABLE,
            3,
            3,
        )
        profile = ComboCorrelationProfile.parse({
            "format_version": 1,
            "executable_sha256": DIGEST,
            "active_component_pairs": [[0, 0]],
            "selected_inactive_pairs": [[3, 3]],
        })
        with (
            patch(
                "dragonsword_accessibility.app.BuildProfile.load",
                return_value=declared_build(),
            ),
            patch(
                "dragonsword_accessibility.app.validate_build",
                return_value=session,
            ),
            patch(
                "dragonsword_accessibility.app.verify_read_path",
                return_value=ReadPathVerificationResult(
                    ReadPathVerificationState.VERIFIED,
                    ReadPathVerificationReason.PE_SIGNATURE_MATCH,
                    "synthetic",
                ),
            ),
            patch(
                "dragonsword_accessibility.app.ActiveSlotObservationProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboVerifierProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboSignalCandidateProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboCorrelationProfile.load",
                return_value=profile,
            ),
            patch(
                "dragonsword_accessibility.app.observe_inactive_combo_signal_candidates",
                return_value=observed,
            ),
        ):
            engine = build_leased_engine(
                Path("build.json"),
                verify_read_path_requested=True,
                observation_profile=Path("active.json"),
                combo_verifier_profile=Path("combo.json"),
                combo_signal_candidate_profile=Path("signal.json"),
                inactive_party_slot=2,
                observe_inactive_combo_signal_candidates_requested=True,
                combo_correlation_profile=Path("catalog.json"),
                match_combo_correlation_requested=True,
                locator=object(),
                handle_backend=object(),
            )

        snapshot = engine.snapshot()
        self.assertIs(snapshot.memory.combo_correlation.status, ComboCorrelationStatus.MATCHED)
        erased = snapshot.memory.inactive_combo_signal_candidates
        self.assertIs(erased.status, InactiveComboSignalCandidateStatus.NOT_REQUESTED)
        self.assertIsNone(erased.selected_party_slot)
        self.assertIsNone(erased.candidate_a)
        self.assertIsNone(erased.candidate_b)
        engine.shutdown()

    def test_correlation_profile_is_loaded_before_build_validation(self) -> None:
        order: list[str] = []
        session = BuildValidationSession(BuildValidationResult(
            state=BuildValidationState.VALIDATED,
            reason=ValidationReason.EXACT_MATCH,
            detail="synthetic",
            executable_sha256=DIGEST,
        ))
        profile = ComboCorrelationProfile.parse({
            "format_version": 1,
            "executable_sha256": DIGEST,
            "active_component_pairs": [[0, 0]],
            "selected_inactive_pairs": [[3, 3]],
        })

        with (
            patch(
                "dragonsword_accessibility.app.BuildProfile.load",
                return_value=declared_build(),
            ),
            patch(
                "dragonsword_accessibility.app.ActiveSlotObservationProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboVerifierProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboSignalCandidateProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboCorrelationProfile.load",
                side_effect=lambda _path: order.append("catalog") or profile,
            ),
            patch(
                "dragonsword_accessibility.app.validate_build",
                side_effect=lambda *_args: order.append("build") or session,
            ),
            patch("dragonsword_accessibility.app.verify_read_path") as verify,
        ):
            engine = build_leased_engine(
                Path("build.json"),
                verify_read_path_requested=True,
                observation_profile=Path("active.json"),
                combo_verifier_profile=Path("combo.json"),
                combo_signal_candidate_profile=Path("signal.json"),
                observe_combo_signal_candidates_requested=True,
                combo_correlation_profile=Path("catalog.json"),
                match_combo_correlation_requested=True,
                locator=object(),
                handle_backend=object(),
            )

        self.assertEqual(order[:2], ["catalog", "build"])
        verify.assert_called_once()
        engine.shutdown()

    def test_unexpected_classifier_failure_is_sanitized_error(self) -> None:
        session = BuildValidationSession(BuildValidationResult(
            state=BuildValidationState.VALIDATED,
            reason=ValidationReason.EXACT_MATCH,
            detail=r"private C:\game\path " + DIGEST,
            executable_sha256=DIGEST,
        ))
        observed = ComboSignalCandidateResult(
            ComboSignalCandidateStatus.OBSERVED,
            ComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
            ComboSampleStability.STABLE,
            0,
            0,
        )
        profile = ComboCorrelationProfile.parse({
            "format_version": 1,
            "executable_sha256": DIGEST,
            "active_component_pairs": [[0, 0]],
            "selected_inactive_pairs": [[3, 3]],
        })
        with (
            patch(
                "dragonsword_accessibility.app.BuildProfile.load",
                return_value=declared_build(),
            ),
            patch(
                "dragonsword_accessibility.app.validate_build",
                return_value=session,
            ),
            patch(
                "dragonsword_accessibility.app.verify_read_path",
                return_value=ReadPathVerificationResult(
                    ReadPathVerificationState.VERIFIED,
                    ReadPathVerificationReason.PE_SIGNATURE_MATCH,
                    "synthetic",
                ),
            ),
            patch(
                "dragonsword_accessibility.app.ActiveSlotObservationProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboVerifierProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboSignalCandidateProfile.load",
                return_value=declared_profile(),
            ),
            patch(
                "dragonsword_accessibility.app.ComboCorrelationProfile.load",
                return_value=profile,
            ),
            patch(
                "dragonsword_accessibility.app.observe_combo_signal_candidates",
                return_value=observed,
            ),
            patch(
                "dragonsword_accessibility.app.match_combo_correlation",
                side_effect=RuntimeError("private"),
            ),
        ):
            engine = build_leased_engine(
                Path("build.json"),
                verify_read_path_requested=True,
                observation_profile=Path("active.json"),
                combo_verifier_profile=Path("combo.json"),
                combo_signal_candidate_profile=Path("signal.json"),
                observe_combo_signal_candidates_requested=True,
                combo_correlation_profile=Path("catalog.json"),
                match_combo_correlation_requested=True,
                locator=object(),
                handle_backend=object(),
            )

        snapshot = engine.snapshot()
        self.assertEqual(snapshot.memory.combo_correlation, ComboCorrelationResult.error())
        self.assertNotIn(DIGEST, snapshot.memory.detail)
        self.assertNotIn(r"C:\game\path", snapshot.memory.detail)
        self.assertIs(
            snapshot.memory.combo_signal_candidates.status,
            ComboSignalCandidateStatus.NOT_REQUESTED,
        )
        engine.shutdown()

    def test_raw_modes_remain_public_and_categorical_status_wording_is_fixed(self) -> None:
        active_raw = ComboSignalCandidateResult(
            ComboSignalCandidateStatus.OBSERVED,
            ComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
            ComboSampleStability.STABLE,
            -128,
            127,
        )
        inactive_raw = InactiveComboSignalCandidateResult(
            InactiveComboSignalCandidateStatus.OBSERVED,
            InactiveComboSignalCandidateReason.STABLE_UNINTERPRETED_CANDIDATES,
            2,
            ComboSampleStability.STABLE,
            9,
            -9,
        )
        application = QApplication.instance() or QApplication([])

        raw_engine = CombatEngine(
            BuildValidationMemoryService(
                combo_signal_candidates=active_raw,
                inactive_combo_signal_candidates=inactive_raw,
            ),
            DisabledInputService(),
        )
        raw_window = MainWindow(raw_engine)
        try:
            self.assertIn("Candidate A: -128", raw_window._combo_signal_candidates_value.text())
            self.assertIn("Candidate B: 127", raw_window._combo_signal_candidates_value.text())
            self.assertIn("Slot 2", raw_window._inactive_combo_signal_candidates_value.text())
            self.assertIn("Candidate A: 9", raw_window._inactive_combo_signal_candidates_value.text())
        finally:
            raw_window.close()
            application.processEvents()

        categories = (
            ComboCorrelationResult.not_requested(),
            ComboCorrelationResult(
                ComboCorrelationStatus.MATCHED,
                ComboCorrelationReason.STABLE_PAIR_IN_CATALOG,
                ComboCorrelationScope.ACTIVE_COMPONENT,
            ),
            ComboCorrelationResult(
                ComboCorrelationStatus.NOT_MATCHED,
                ComboCorrelationReason.STABLE_PAIR_NOT_IN_CATALOG,
                ComboCorrelationScope.SELECTED_INACTIVE,
            ),
            ComboCorrelationResult.changed(ComboCorrelationScope.ACTIVE_COMPONENT),
            ComboCorrelationResult.unavailable(ComboCorrelationScope.SELECTED_INACTIVE),
            ComboCorrelationResult.refused(),
            ComboCorrelationResult.error(),
        )
        for category in categories:
            with self.subTest(status=category.status):
                engine = CombatEngine(
                    BuildValidationMemoryService(combo_correlation=category),
                    DisabledInputService(),
                )
                snapshot = engine.snapshot()
                window = MainWindow(engine)
                try:
                    text = window._combo_correlation_value.text()
                    self.assertIn(category.status.value, text)
                    self.assertIn("identifies no prompt", text)
                    self.assertFalse(snapshot.memory.state_available)
                    self.assertIs(snapshot.automation, AutomationState.UNAVAILABLE)
                    self.assertFalse(snapshot.input_available)
                    self.assertEqual(snapshot.allowed_inputs, ())
                finally:
                    window.close()
                    application.processEvents()


if __name__ == "__main__":
    unittest.main()
