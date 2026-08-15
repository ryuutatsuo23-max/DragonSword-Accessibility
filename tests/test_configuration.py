from __future__ import annotations

import json
from dataclasses import fields, FrozenInstanceError
from pathlib import Path
import tempfile
import unittest

from PySide6.QtCore import QIODevice, QSaveFile, QStandardPaths

from dragonsword_accessibility.models import (
    ConfigurationStatus,
    InterfaceColorScheme,
    InterfacePreferences,
    InterfaceTextScale,
)
from dragonsword_accessibility.services.configuration import (
    ConfigurationService,
    SETTINGS_FILENAME,
)


def document(scale: object = 100, scheme: object = "system") -> dict[str, object]:
    return {
        "schema_version": 1,
        "ui": {
            "text_scale_percent": scale,
            "color_scheme": scheme,
        },
    }


class FakeSaveFile:
    def __init__(
        self,
        *,
        open_ok: bool = True,
        write_ok: bool = True,
        commit_ok: bool = True,
        raise_stage: str | None = None,
    ) -> None:
        self.open_ok = open_ok
        self.write_ok = write_ok
        self.commit_ok = commit_ok
        self.raise_stage = raise_stage
        self.fallback_values: list[bool] = []
        self.payload = b""
        self.cancel_calls = 0

    def setDirectWriteFallback(self, enabled: bool) -> None:
        if self.raise_stage == "fallback":
            raise RuntimeError("private fallback failure")
        self.fallback_values.append(enabled)

    def open(self, _mode: object) -> bool:
        if self.raise_stage == "open":
            raise RuntimeError("private open failure")
        return self.open_ok

    def write(self, data: bytes) -> int:
        if self.raise_stage == "write":
            raise RuntimeError("private write failure")
        self.payload = bytes(data)
        return len(data) if self.write_ok else max(0, len(data) - 1)

    def commit(self) -> bool:
        if self.raise_stage == "commit":
            raise RuntimeError("private commit failure")
        return self.commit_ok

    def cancelWriting(self) -> None:
        self.cancel_calls += 1
        if self.raise_stage == "cancel":
            raise RuntimeError("private cancellation failure")


class CommitRefusingRealSaveFile:
    """Exercise QSaveFile's real temporary-file path without replacing target."""

    def __init__(self, path: str, cancel_counts: list[int]) -> None:
        self._file = QSaveFile(path)
        self._cancel_counts = cancel_counts

    def setDirectWriteFallback(self, enabled: bool) -> None:
        self._file.setDirectWriteFallback(enabled)

    def open(self, mode: QIODevice.OpenModeFlag) -> bool:
        return self._file.open(mode)

    def write(self, data: bytes) -> int:
        return self._file.write(data)

    def commit(self) -> bool:
        return False

    def cancelWriting(self) -> None:
        self._cancel_counts.append(1)
        self._file.cancelWriting()


class ConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "isolated-config"
        self.path = self.root / SETTINGS_FILENAME

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write(self, value: object) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(value), encoding="utf-8")

    def test_missing_file_loads_defaults_without_creating_directory(self) -> None:
        result = ConfigurationService(self.root).load()
        self.assertEqual(result.preferences, InterfacePreferences())
        self.assertEqual(result.status, ConfigurationStatus.DEFAULTS_MISSING)
        self.assertFalse(self.root.exists())

    def test_valid_file_loads_exactly(self) -> None:
        self.write(document(150, "high_contrast_dark"))
        result = ConfigurationService(self.root).load()
        self.assertEqual(
            result.preferences,
            InterfacePreferences(
                InterfaceTextScale.EXTRA_LARGE,
                InterfaceColorScheme.HIGH_CONTRAST_DARK,
            ),
        )
        self.assertEqual(result.status, ConfigurationStatus.LOADED)

    def test_public_preference_contract_contains_only_two_typed_choices(self) -> None:
        self.assertEqual(
            [value.value for value in InterfaceTextScale], [100, 125, 150]
        )
        self.assertEqual(
            [value.value for value in InterfaceColorScheme],
            ["system", "high_contrast_dark"],
        )
        self.assertEqual(
            [field.name for field in fields(InterfacePreferences)],
            ["text_scale", "color_scheme"],
        )

    def test_exact_round_trip_for_every_allowed_value(self) -> None:
        service = ConfigurationService(self.root)
        for scale in InterfaceTextScale:
            for scheme in InterfaceColorScheme:
                with self.subTest(scale=scale, scheme=scheme):
                    preferences = InterfacePreferences(scale, scheme)
                    saved = service.save(preferences)
                    self.assertEqual(saved.status, ConfigurationStatus.SAVED)
                    self.assertEqual(service.load().preferences, preferences)
                    parsed = json.loads(self.path.read_text(encoding="utf-8"))
                    self.assertEqual(parsed, document(scale.value, scheme.value))

    def test_malformed_duplicate_missing_unknown_and_unsupported_are_refused(self) -> None:
        cases = {
            "malformed": "{",
            "duplicate_root": (
                '{"schema_version":1,"schema_version":1,"ui":'
                '{"text_scale_percent":100,"color_scheme":"system"}}'
            ),
            "duplicate_nested": (
                '{"schema_version":1,"ui":{"text_scale_percent":100,'
                '"text_scale_percent":125,"color_scheme":"system"}}'
            ),
            "missing_root": json.dumps({"schema_version": 1}),
            "missing_version": json.dumps({"ui": document()["ui"]}),
            "missing_nested": json.dumps({
                "schema_version": 1,
                "ui": {"text_scale_percent": 100},
            }),
            "unknown_root": json.dumps(document() | {"extra": 1}),
            "unknown_nested": json.dumps({
                "schema_version": 1,
                "ui": document()["ui"] | {"extra": 1},
            }),
            "unsupported_version": json.dumps(document() | {"schema_version": 2}),
            "boolean_version": json.dumps(document() | {"schema_version": True}),
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                self.root.mkdir(parents=True, exist_ok=True)
                self.path.write_text(text, encoding="utf-8")
                result = ConfigurationService(self.root).load()
                self.assertEqual(result.preferences, InterfacePreferences())
                self.assertEqual(result.status, ConfigurationStatus.DEFAULTS_INVALID)

    def test_invalid_containers_types_values_and_scheme_are_refused(self) -> None:
        cases = (
            [],
            None,
            True,
            1,
            "root",
            {"schema_version": 1, "ui": []},
            {"schema_version": 1, "ui": None},
            {"schema_version": 1, "ui": True},
            {"schema_version": 1, "ui": "values"},
            document(True),
            document(False),
            document(100.0),
            document("100"),
            document(99),
            document(175),
            document(100, True),
            document(100, 1),
            document(100, "dark"),
        )
        for value in cases:
            with self.subTest(value=value):
                self.write(value)
                result = ConfigurationService(self.root).load()
                self.assertEqual(result.preferences, InterfacePreferences())
                self.assertEqual(result.status, ConfigurationStatus.DEFAULTS_INVALID)

    def test_invalid_data_is_not_modified_during_load(self) -> None:
        original = b'{"schema_version": 99, "private": "keep exact"}'
        self.root.mkdir(parents=True)
        self.path.write_bytes(original)
        ConfigurationService(self.root).load()
        self.assertEqual(self.path.read_bytes(), original)

    def test_atomic_save_disables_direct_write_fallback(self) -> None:
        fake = FakeSaveFile()
        service = ConfigurationService(
            self.root, save_file_factory=lambda _path: fake
        )
        result = service.save(InterfacePreferences())
        self.assertEqual(result.status, ConfigurationStatus.SAVED)
        self.assertEqual(fake.fallback_values, [False])
        self.assertEqual(json.loads(fake.payload), document())
        self.assertTrue(self.root.is_dir())

    def test_open_write_and_commit_failures_preserve_previous_file(self) -> None:
        self.write(document(125, "system"))
        original = self.path.read_bytes()
        failures = (
            FakeSaveFile(open_ok=False),
            FakeSaveFile(write_ok=False),
            FakeSaveFile(commit_ok=False),
            FakeSaveFile(raise_stage="open"),
            FakeSaveFile(raise_stage="write"),
            FakeSaveFile(raise_stage="commit"),
            FakeSaveFile(raise_stage="fallback"),
            FakeSaveFile(commit_ok=False, raise_stage="cancel"),
        )
        for fake in failures:
            with self.subTest(fake=fake):
                result = ConfigurationService(
                    self.root, save_file_factory=lambda _path, value=fake: value
                ).save(InterfacePreferences(InterfaceTextScale.EXTRA_LARGE))
                self.assertEqual(
                    result.status, ConfigurationStatus.SAVE_FAILED_PRESERVED
                )
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(fake.cancel_calls, 1)

    def test_real_qsavefile_commit_refusal_preserves_and_reloads_previous_file(self) -> None:
        self.write(document(125, "system"))
        original = self.path.read_bytes()
        cancel_counts: list[int] = []

        def factory(path: str) -> CommitRefusingRealSaveFile:
            return CommitRefusingRealSaveFile(path, cancel_counts)

        service = ConfigurationService(self.root, save_file_factory=factory)
        result = service.save(InterfacePreferences(
            InterfaceTextScale.EXTRA_LARGE,
            InterfaceColorScheme.HIGH_CONTRAST_DARK,
        ))

        self.assertEqual(result.status, ConfigurationStatus.SAVE_FAILED_PRESERVED)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(cancel_counts, [1])
        self.assertEqual(
            service.load().preferences,
            InterfacePreferences(InterfaceTextScale.LARGE),
        )
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_directory_factory_and_cleanup_failures_are_contained(self) -> None:
        blocker = Path(self.temporary.name) / "not-a-directory"
        blocker.write_text("preserve", encoding="utf-8")
        directory_result = ConfigurationService(blocker).save(
            InterfacePreferences()
        )
        self.assertEqual(
            directory_result.status, ConfigurationStatus.SAVE_FAILED_PRESERVED
        )
        self.assertEqual(blocker.read_text(encoding="utf-8"), "preserve")

        self.root.mkdir(parents=True, exist_ok=True)

        def fail_factory(_path: str) -> FakeSaveFile:
            raise RuntimeError("private factory failure")

        factory_result = ConfigurationService(
            self.root, save_file_factory=fail_factory
        ).save(InterfacePreferences())
        self.assertEqual(
            factory_result.status, ConfigurationStatus.SAVE_FAILED_PRESERVED
        )
        self.assertFalse(self.path.exists())

    def test_empty_standard_path_fails_safely_without_creating_or_exposing(self) -> None:
        service = ConfigurationService(standard_path_provider=lambda _kind: "")
        loaded = service.load()
        saved = service.save(InterfacePreferences())
        self.assertEqual(loaded.status, ConfigurationStatus.DEFAULTS_INVALID)
        self.assertEqual(saved.status, ConfigurationStatus.SAVE_FAILED_PRESERVED)

    def test_standard_path_failure_is_sanitized_and_typed_values_are_enforced(self) -> None:
        def fail(_kind: object) -> str:
            raise RuntimeError("private path and native exception")

        service = ConfigurationService(standard_path_provider=fail)
        self.assertEqual(service.load().status, ConfigurationStatus.DEFAULTS_INVALID)
        self.assertEqual(
            service.save(InterfacePreferences()).status,
            ConfigurationStatus.SAVE_FAILED_PRESERVED,
        )
        with self.assertRaises(TypeError):
            InterfacePreferences(100)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            InterfacePreferences(
                InterfaceTextScale.DEFAULT, "system"  # type: ignore[arg-type]
            )
        preferences = InterfacePreferences()
        with self.assertRaises(FrozenInstanceError):
            preferences.text_scale = InterfaceTextScale.LARGE  # type: ignore[misc]

    def test_standard_location_contract_and_public_results_are_sanitized(self) -> None:
        calls: list[object] = []
        service = ConfigurationService(
            standard_path_provider=lambda kind: (
                calls.append(kind) or str(self.root)
            )
        )
        result = service.load()
        self.assertEqual(calls, [QStandardPaths.StandardLocation.AppConfigLocation])
        public = f"{result.status.value} {result.preferences!r}"
        self.assertNotIn(str(self.root), public)
        self.assertNotIn("exception", public.lower())
        self.assertNotIn("error", public.lower())


if __name__ == "__main__":
    unittest.main()
