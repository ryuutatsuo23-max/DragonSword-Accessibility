from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.memory.build_validation import (
    BuildProfile,
    BuildValidationResult,
    BuildValidationSession,
    ExecutableIdentity,
    ExecutableNotFoundError,
    ProcessNotFoundError,
    ValidationReason,
    validate_build,
    validate_loaded_profile,
)
from dragonsword_accessibility.memory.process import (
    PROCESS_QUERY_LIMITED_INFORMATION,
    PROCESS_VM_READ,
    ProcessAccessError,
)
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationReason,
    ReadPathVerificationResult,
)
from dragonsword_accessibility.models import (
    BuildValidationState,
    ReadPathVerificationState,
)
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.ui.main_window import MainWindow


class SyntheticLocator:
    def __init__(
        self,
        identity: ExecutableIdentity | None = None,
        error: Exception | None = None,
    ) -> None:
        self.identity = identity
        self.error = error
        self.requests: list[tuple[str, str]] = []

    def locate(self, process_name: str, module_name: str) -> ExecutableIdentity:
        self.requests.append((process_name, module_name))
        if self.error is not None:
            raise self.error
        if self.identity is None:
            raise AssertionError("Synthetic locator has no configured outcome")
        return self.identity


class SyntheticHandleBackend:
    def __init__(
        self,
        open_error: Exception | None = None,
        identity_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.open_error = open_error
        self.identity_error = identity_error
        self.close_error = close_error
        self.open_calls: list[tuple[int, int]] = []
        self.identity_checks: list[tuple[int, object, ExecutableIdentity]] = []
        self.closed_handles: list[object] = []
        self.handle = object()

    def open_process(self, process_id: int, desired_access: int) -> object:
        self.open_calls.append((process_id, desired_access))
        if self.open_error is not None:
            raise self.open_error
        return self.handle

    def verify_identity(
        self,
        process_id: int,
        handle: object,
        identity: ExecutableIdentity,
    ) -> None:
        self.identity_checks.append((process_id, handle, identity))
        if self.identity_error is not None:
            raise self.identity_error

    def close_handle(self, handle: object) -> None:
        self.closed_handles.append(handle)
        if self.close_error is not None:
            raise self.close_error


class BuildValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.executable = self.root / "FakeGame.exe"
        self.executable.write_bytes(b"synthetic executable fixture\x00\x01")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _identity(self, path: Path | None = None) -> ExecutableIdentity:
        return ExecutableIdentity(
            process_id=4242,
            process_name="FakeGame.exe",
            module_name="FakeGame.exe",
            path=path or self.executable,
            module_base=0x140000000,
        )

    def _write_profile(
        self,
        *,
        size: int | None = None,
        digest: str | None = None,
        raw: object | None = None,
    ) -> Path:
        profile = self.root / "profile.json"
        if raw is None:
            raw = {
                "format_version": 1,
                "label": "Synthetic build",
                "process_name": "FakeGame.exe",
                "module_name": "FakeGame.exe",
                "executable_size": (
                    self.executable.stat().st_size if size is None else size
                ),
                "executable_sha256": digest
                or hashlib.sha256(self.executable.read_bytes()).hexdigest(),
            }
        profile.write_text(json.dumps(raw), encoding="utf-8")
        return profile

    def _loaded_profile(self, path: Path | None = None) -> BuildProfile:
        return BuildProfile.load(path or self._write_profile())

    @staticmethod
    def _result_contract(session: BuildValidationSession) -> tuple[object, ...]:
        result = session.result
        return (
            result.state,
            result.reason,
            result.detail,
            result.build_label,
            result.identity,
            result.executable_sha256,
            result.accepted,
            session.process is not None,
        )

    def test_loaded_profile_and_path_wrapper_have_identical_accepted_contract(self) -> None:
        path = self._write_profile()
        path_backend = SyntheticHandleBackend()
        loaded_backend = SyntheticHandleBackend()
        path_session = validate_build(
            path, SyntheticLocator(self._identity()), path_backend
        )
        loaded_session = validate_loaded_profile(
            BuildProfile.load(path),
            SyntheticLocator(self._identity()),
            loaded_backend,
        )
        try:
            self.assertEqual(
                self._result_contract(path_session),
                self._result_contract(loaded_session),
            )
            self.assertEqual(len(path_backend.open_calls), 1)
            self.assertEqual(len(loaded_backend.open_calls), 1)
        finally:
            path_session.close()
            loaded_session.close()

    def test_path_wrapper_loads_once_and_delegates(self) -> None:
        path = self._write_profile()
        original_load = BuildProfile.load
        calls: list[Path] = []

        def counted_load(profile_path: Path) -> BuildProfile:
            calls.append(profile_path)
            return original_load(profile_path)

        BuildProfile.load = counted_load  # type: ignore[method-assign]
        try:
            session = validate_build(
                path, SyntheticLocator(self._identity()), SyntheticHandleBackend()
            )
        finally:
            BuildProfile.load = original_load  # type: ignore[method-assign]
        try:
            self.assertTrue(session.result.accepted)
            self.assertEqual(calls, [path])
        finally:
            session.close()

    def test_loaded_profile_computes_executable_hash_at_most_once(self) -> None:
        import dragonsword_accessibility.memory.build_validation as module

        original_hash = module.file_sha256
        calls: list[Path] = []

        def counted_hash(path: Path) -> str:
            calls.append(path)
            return original_hash(path)

        module.file_sha256 = counted_hash
        try:
            session = validate_loaded_profile(
                self._loaded_profile(),
                SyntheticLocator(self._identity()),
                SyntheticHandleBackend(),
            )
        finally:
            module.file_sha256 = original_hash
        try:
            self.assertTrue(session.result.accepted)
            self.assertEqual(calls, [self.executable])
        finally:
            session.close()

    def test_loaded_profile_never_reloads_a_path(self) -> None:
        profile = self._loaded_profile()
        original_load = BuildProfile.load
        calls: list[Path] = []

        def forbidden_load(path: Path) -> BuildProfile:
            calls.append(path)
            raise AssertionError("loaded-profile validation must not read a path")

        BuildProfile.load = forbidden_load  # type: ignore[method-assign]
        try:
            session = validate_loaded_profile(
                profile,
                SyntheticLocator(self._identity()),
                SyntheticHandleBackend(),
            )
        finally:
            BuildProfile.load = original_load  # type: ignore[method-assign]
        try:
            self.assertTrue(session.result.accepted)
            self.assertEqual(calls, [])
        finally:
            session.close()

    def test_size_refusal_precedes_hash_and_discovery_refusal_precedes_handle(self) -> None:
        import dragonsword_accessibility.memory.build_validation as module

        original_hash = module.file_sha256
        hash_calls: list[Path] = []

        def counted_hash(path: Path) -> str:
            hash_calls.append(path)
            return original_hash(path)

        module.file_sha256 = counted_hash
        try:
            size_backend = SyntheticHandleBackend()
            size_session = validate_loaded_profile(
                self._loaded_profile(),
                SyntheticLocator(self._identity()),
                size_backend,
            )
            size_session.close()

            wrong_size_backend = SyntheticHandleBackend()
            wrong_size = BuildProfile(
                1,
                "Synthetic build",
                "FakeGame.exe",
                "FakeGame.exe",
                self.executable.stat().st_size + 1,
                hashlib.sha256(self.executable.read_bytes()).hexdigest(),
            )
            refused = validate_loaded_profile(
                wrong_size,
                SyntheticLocator(self._identity()),
                wrong_size_backend,
            )

            discovery_backend = SyntheticHandleBackend()
            discovery = validate_loaded_profile(
                self._loaded_profile(),
                SyntheticLocator(error=ProcessNotFoundError("synthetic missing")),
                discovery_backend,
            )
        finally:
            module.file_sha256 = original_hash

        self.assertTrue(size_session.result.accepted)
        self.assertEqual(hash_calls, [self.executable])
        self.assertIs(refused.result.reason, ValidationReason.WRONG_SIZE)
        self.assertEqual(wrong_size_backend.closed_handles, [wrong_size_backend.handle])
        self.assertIs(discovery.result.reason, ValidationReason.PROCESS_MISSING)
        self.assertEqual(discovery_backend.open_calls, [])

    def test_partial_cleanup_failure_is_categorical_and_not_retried(self) -> None:
        backend = SyntheticHandleBackend(
            close_error=RuntimeError("private cleanup failure")
        )
        session = validate_loaded_profile(
            self._loaded_profile(),
            SyntheticLocator(self._identity(self.root / "missing.exe")),
            backend,
        )
        self.assertIs(session.result.state, BuildValidationState.ERROR)
        self.assertIs(session.result.reason, ValidationReason.UNEXPECTED_FAILURE)
        self.assertIsNone(session.process)
        self.assertEqual(backend.closed_handles, [backend.handle])
        session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_loaded_profile_refusal_and_error_match_path_wrapper(self) -> None:
        path = self._write_profile()
        profile = BuildProfile.load(path)
        for error in (
            ProcessNotFoundError("synthetic missing"),
            RuntimeError("synthetic unexpected"),
        ):
            with self.subTest(error=type(error).__name__):
                path_session = validate_build(
                    path, SyntheticLocator(error=error), SyntheticHandleBackend()
                )
                loaded_session = validate_loaded_profile(
                    profile, SyntheticLocator(error=error), SyntheticHandleBackend()
                )
                self.assertEqual(
                    self._result_contract(path_session),
                    self._result_contract(loaded_session),
                )

    def test_loaded_profile_partial_construction_closes_once(self) -> None:
        backend = SyntheticHandleBackend()
        session = validate_loaded_profile(
            self._loaded_profile(),
            SyntheticLocator(self._identity(self.root / "missing.exe")),
            backend,
        )
        self.assertEqual(session.result.reason, ValidationReason.EXECUTABLE_MISSING)
        self.assertIsNone(session.process)
        self.assertEqual(backend.closed_handles, [backend.handle])
        session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_loaded_profile_rejects_foreign_profile_without_discovery(self) -> None:
        locator = SyntheticLocator(self._identity())
        session = validate_loaded_profile(  # type: ignore[arg-type]
            object(), locator, SyntheticHandleBackend()
        )
        self.assertEqual(session.result.state, BuildValidationState.ERROR)
        self.assertEqual(locator.requests, [])

    def test_loaded_profile_has_only_explicit_timing_and_monitor_callers(self) -> None:
        production = Path(__file__).resolve().parents[1] / "src" / "dragonsword_accessibility"
        root = Path(__file__).resolve().parents[1]
        references: list[str] = []
        for path in production.rglob("*.py"):
            if path.name == "build_validation.py":
                continue
            if "validate_loaded_profile" in path.read_text(encoding="utf-8"):
                references.append(path.relative_to(root).as_posix())
        runtime_relative = (
            "src/dragonsword_accessibility/services/"
            "target_lock_monitor_runtime.py"
        )
        self.assertEqual(
            references,
            ["src/dragonsword_accessibility/app.py", runtime_relative],
        )

        app_path = production / "app.py"
        source = app_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        direct_imports = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and node.module
            == "dragonsword_accessibility.memory.build_validation"
            and any(alias.name == "validate_loaded_profile" for alias in node.names)
        ]
        direct_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "validate_loaded_profile"
        ]
        self.assertEqual(len(direct_imports), 1)
        self.assertEqual(len(direct_calls), 1)
        timing_factory = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
            and node.name == "_default_target_lock_timing_factory"
        )
        self.assertIn(direct_imports[0], list(ast.walk(timing_factory)))
        self.assertIn(direct_calls[0], list(ast.walk(timing_factory)))

        runtime_path = root / runtime_relative
        runtime_source = runtime_path.read_text(encoding="utf-8")
        runtime_tree = ast.parse(runtime_source)
        runtime_imports = [
            node
            for node in ast.walk(runtime_tree)
            if isinstance(node, ast.ImportFrom)
            and node.module == "dragonsword_accessibility.memory.build_validation"
            and any(alias.name == "validate_loaded_profile" for alias in node.names)
        ]
        runtime_calls = [
            node
            for node in ast.walk(runtime_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "validate_loaded_profile"
        ]
        self.assertEqual(len(runtime_imports), 1)
        self.assertEqual(len(runtime_calls), 1)
        for forbidden in (
            "importlib",
            "import_module",
            "_build_contract",
            '"validate_loaded_"',
        ):
            self.assertNotIn(forbidden, source)
        concealed_calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"exec", "eval"}
        ]
        self.assertEqual(concealed_calls, [])

        ordinary_callers: list[str] = []
        for path in production.rglob("*.py"):
            if "validate_build(" in path.read_text(encoding="utf-8"):
                ordinary_callers.append(path.relative_to(root).as_posix())
        self.assertEqual(
            sorted(ordinary_callers),
            [
                "src/dragonsword_accessibility/app.py",
                "src/dragonsword_accessibility/memory/build_validation.py",
                "src/dragonsword_accessibility/services/armed_inactive_combo.py",
            ],
        )

    def test_exact_match_opens_only_read_only_handle_and_closes_cleanly(self) -> None:
        backend = SyntheticHandleBackend()
        session = validate_build(
            self._write_profile(), SyntheticLocator(self._identity()), backend
        )

        self.assertTrue(session.result.accepted)
        self.assertEqual(session.result.reason, ValidationReason.EXACT_MATCH)
        self.assertEqual(
            backend.open_calls,
            [(4242, PROCESS_VM_READ | PROCESS_QUERY_LIMITED_INFORMATION)],
        )
        self.assertIsNotNone(session.process)

        session.close()
        session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_wrong_size_refuses_after_binding_and_closes_process(self) -> None:
        backend = SyntheticHandleBackend()
        session = validate_build(
            self._write_profile(size=self.executable.stat().st_size + 1),
            SyntheticLocator(self._identity()),
            backend,
        )
        self.assertEqual(session.result.reason, ValidationReason.WRONG_SIZE)
        self.assertFalse(session.result.accepted)
        self.assertEqual(
            backend.open_calls,
            [(4242, PROCESS_VM_READ | PROCESS_QUERY_LIMITED_INFORMATION)],
        )
        self.assertEqual(len(backend.identity_checks), 1)
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_wrong_hash_refuses_after_binding_and_closes_process(self) -> None:
        backend = SyntheticHandleBackend()
        session = validate_build(
            self._write_profile(digest="0" * 64),
            SyntheticLocator(self._identity()),
            backend,
        )
        self.assertEqual(session.result.reason, ValidationReason.WRONG_HASH)
        self.assertEqual(
            backend.open_calls,
            [(4242, PROCESS_VM_READ | PROCESS_QUERY_LIMITED_INFORMATION)],
        )
        self.assertEqual(len(backend.identity_checks), 1)
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_missing_process_is_explicit_refusal(self) -> None:
        session = validate_build(
            self._write_profile(),
            SyntheticLocator(error=ProcessNotFoundError("FakeGame.exe is not running")),
            SyntheticHandleBackend(),
        )
        self.assertEqual(session.result.reason, ValidationReason.PROCESS_MISSING)
        self.assertEqual(session.result.state, BuildValidationState.REFUSED)

    def test_missing_executable_is_explicit_refusal(self) -> None:
        session = validate_build(
            self._write_profile(),
            SyntheticLocator(
                error=ExecutableNotFoundError("FakeGame.exe module is unavailable")
            ),
            SyntheticHandleBackend(),
        )
        self.assertEqual(session.result.reason, ValidationReason.EXECUTABLE_MISSING)

    def test_disappearing_executable_is_explicit_refusal(self) -> None:
        session = validate_build(
            self._write_profile(),
            SyntheticLocator(self._identity(self.root / "missing.exe")),
            SyntheticHandleBackend(),
        )
        self.assertEqual(session.result.reason, ValidationReason.EXECUTABLE_MISSING)

    def test_mismatched_discovered_identity_fails_closed(self) -> None:
        identity = ExecutableIdentity(
            process_id=4242,
            process_name="Different.exe",
            module_name="FakeGame.exe",
            path=self.executable,
            module_base=0x140000000,
        )
        backend = SyntheticHandleBackend()
        session = validate_build(
            self._write_profile(), SyntheticLocator(identity), backend
        )
        self.assertEqual(session.result.reason, ValidationReason.IDENTITY_MISMATCH)
        self.assertEqual(backend.open_calls, [])

    def test_malformed_profile_refuses_without_discovery(self) -> None:
        locator = SyntheticLocator(self._identity())
        session = validate_build(
            self._write_profile(raw={"format_version": 1}),
            locator,
            SyntheticHandleBackend(),
        )
        self.assertEqual(session.result.reason, ValidationReason.PROFILE_MALFORMED)
        self.assertEqual(locator.requests, [])

    def test_unknown_profile_field_refuses_before_discovery_or_access(self) -> None:
        raw = {
            "format_version": 1,
            "label": "Synthetic build",
            "process_name": "FakeGame.exe",
            "module_name": "FakeGame.exe",
            "executable_size": self.executable.stat().st_size,
            "executable_sha256": hashlib.sha256(
                self.executable.read_bytes()
            ).hexdigest(),
            "combat_offset": "0x1234",
        }
        locator = SyntheticLocator(self._identity())
        backend = SyntheticHandleBackend()

        session = validate_build(
            self._write_profile(raw=raw), locator, backend
        )

        self.assertEqual(session.result.state, BuildValidationState.REFUSED)
        self.assertEqual(session.result.reason, ValidationReason.PROFILE_MALFORMED)
        self.assertIn("combat_offset", session.result.detail)
        self.assertEqual(locator.requests, [])
        self.assertEqual(backend.open_calls, [])

    def test_runtime_module_base_remains_outside_strict_profile_contract(self) -> None:
        raw = {
            "format_version": 1,
            "process_name": "FakeGame.exe",
            "module_name": "FakeGame.exe",
            "executable_size": self.executable.stat().st_size,
            "executable_sha256": hashlib.sha256(
                self.executable.read_bytes()
            ).hexdigest(),
            "module_base": 0x140000000,
        }
        locator = SyntheticLocator(self._identity())
        backend = SyntheticHandleBackend()

        session = validate_build(self._write_profile(raw=raw), locator, backend)

        self.assertEqual(session.result.reason, ValidationReason.PROFILE_MALFORMED)
        self.assertEqual(locator.requests, [])
        self.assertEqual(backend.open_calls, [])

    def test_profile_label_is_optional_metadata(self) -> None:
        raw = {
            "format_version": 1,
            "process_name": "FakeGame.exe",
            "module_name": "FakeGame.exe",
            "executable_size": self.executable.stat().st_size,
            "executable_sha256": hashlib.sha256(
                self.executable.read_bytes()
            ).hexdigest(),
        }
        session = validate_build(
            self._write_profile(raw=raw),
            SyntheticLocator(self._identity()),
            SyntheticHandleBackend(),
        )
        try:
            self.assertTrue(session.result.accepted)
            self.assertEqual(session.result.build_label, "FakeGame.exe")
        finally:
            session.close()

    def test_access_failure_is_explicit_refusal(self) -> None:
        session = validate_build(
            self._write_profile(),
            SyntheticLocator(self._identity()),
            SyntheticHandleBackend(ProcessAccessError("access denied")),
        )
        self.assertEqual(session.result.reason, ValidationReason.ACCESS_FAILURE)
        self.assertFalse(session.result.accepted)

    def test_unexpected_discovery_failure_fails_closed(self) -> None:
        session = validate_build(
            self._write_profile(),
            SyntheticLocator(error=RuntimeError("unexpected synthetic failure")),
            SyntheticHandleBackend(),
        )
        self.assertEqual(session.result.state, BuildValidationState.ERROR)
        self.assertEqual(session.result.reason, ValidationReason.UNEXPECTED_FAILURE)
        self.assertFalse(session.result.accepted)

    def test_memory_service_never_exposes_combat_state(self) -> None:
        session = BuildValidationSession(
            BuildValidationResult(
                state=BuildValidationState.REFUSED,
                reason=ValidationReason.WRONG_HASH,
                detail="Synthetic mismatch.",
                build_label="Synthetic build",
            )
        )
        status = BuildValidationMemoryService(session).status()
        self.assertFalse(status.connected)
        self.assertFalse(status.state_available)
        self.assertIn("Executable SHA-256 does not match", status.detail)

    def test_diagnostic_ui_shows_refusal_reason(self) -> None:
        application = QApplication.instance() or QApplication([])
        session = BuildValidationSession(
            BuildValidationResult(
                state=BuildValidationState.REFUSED,
                reason=ValidationReason.WRONG_SIZE,
                detail="Actual size 5; expected 7.",
                build_label="Synthetic build",
            )
        )
        verification = ReadPathVerificationResult(
            ReadPathVerificationState.REFUSED,
            ReadPathVerificationReason.SIGNATURE_MISMATCH,
            "The single read did not match the required PE signature.",
        )
        window = MainWindow(
            CombatEngine(
                BuildValidationMemoryService(session, verification),
                DisabledInputService(),
            )
        )
        try:
            window.show()
            application.processEvents()
            self.assertIn("Refused", window._build_value.text())
            self.assertIn("Executable size does not match", window._build_detail_value.text())
            self.assertIn("Actual size 5", window._build_detail_value.text())
            self.assertIn("Refused", window._read_path_value.text())
            self.assertIn("PE signature", window._read_path_value.text())
            self.assertNotIn("0x", window._read_path_value.text())
        finally:
            window.close()
            application.processEvents()


if __name__ == "__main__":
    unittest.main()
