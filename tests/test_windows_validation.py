from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from dragonsword_accessibility.app import build_engine, parse_args
from tests.test_observation_lease_wiring import build_leased_engine
from dragonsword_accessibility.memory.build_validation import (
    ExecutableIdentityError,
    ProcessNotFoundError,
    UnsupportedOperatingSystemError,
    ValidationReason,
    validate_build,
)
from dragonsword_accessibility.memory.process import (
    READ_ONLY_PROCESS_ACCESS,
    ProcessAccessError,
)
from dragonsword_accessibility.memory.windows import (
    ModuleEntry,
    ProcessEntry,
    TARGET_EXECUTABLE_NAME,
    Win32ReadOnlyHandleBackend,
    WindowsExecutableLocator,
    create_windows_backends,
)
from dragonsword_accessibility.models import (
    BuildValidationState,
    ReadPathVerificationState,
)


class SyntheticWindowsApi:
    def __init__(
        self,
        executable: Path,
        *,
        processes: list[ProcessEntry] | None = None,
        modules: list[ModuleEntry] | None = None,
        module_batches: list[list[ModuleEntry]] | None = None,
        query_paths: list[Path] | None = None,
        creation_times: list[int] | None = None,
        active_states: list[bool] | None = None,
        path_error: Exception | None = None,
        open_error: Exception | None = None,
        read_payload: bytes = b"MZ",
        read_error: Exception | None = None,
    ) -> None:
        self.executable = executable
        self.processes = processes or []
        self.modules = modules or []
        self.module_batches = module_batches
        self.query_paths = query_paths or [executable]
        self.creation_times = creation_times or [123456789]
        self.active_states = active_states or [True]
        self.path_error = path_error
        self.open_error = open_error
        self.read_payload = read_payload
        self.read_error = read_error
        self.open_calls: list[tuple[int, int]] = []
        self.read_calls: list[tuple[object, int, int]] = []
        self.closed_handles: list[object] = []
        self.module_entry_calls = 0
        self.path_query_calls = 0
        self.creation_time_calls = 0
        self.active_calls = 0
        self._next_handle = 0

    def _handle(self, label: str) -> tuple[str, int]:
        self._next_handle += 1
        return label, self._next_handle

    def create_process_snapshot(self) -> object:
        return self._handle("process-snapshot")

    def process_entries(self, snapshot: object) -> list[ProcessEntry]:
        return self.processes

    def create_module_snapshot(self, process_id: int) -> object:
        return self._handle("module-snapshot")

    def module_entries(self, snapshot: object) -> list[ModuleEntry]:
        if self.module_batches is None:
            return self.modules
        index = min(self.module_entry_calls, len(self.module_batches) - 1)
        self.module_entry_calls += 1
        return self.module_batches[index]

    def open_process(self, process_id: int, desired_access: int) -> object:
        self.open_calls.append((process_id, desired_access))
        if self.open_error is not None:
            raise self.open_error
        return self._handle("process")

    def query_full_process_image_name(self, process: object) -> Path:
        if self.path_error is not None:
            raise self.path_error
        index = min(self.path_query_calls, len(self.query_paths) - 1)
        self.path_query_calls += 1
        return self.query_paths[index]

    def process_creation_time(self, process: object) -> int:
        index = min(self.creation_time_calls, len(self.creation_times) - 1)
        self.creation_time_calls += 1
        return self.creation_times[index]

    def is_process_active(self, process: object) -> bool:
        index = min(self.active_calls, len(self.active_states) - 1)
        self.active_calls += 1
        return self.active_states[index]

    def read_process_memory(
        self, process: object, address: int, length: int
    ) -> bytes:
        self.read_calls.append((process, address, length))
        if self.read_error is not None:
            raise self.read_error
        return self.read_payload

    def close_handle(self, handle: object) -> None:
        self.closed_handles.append(handle)


class ExplodingLiveDependency:
    def locate(self, *_: object) -> object:
        raise AssertionError("default startup attempted live discovery")

    def open_process(self, *_: object) -> object:
        raise AssertionError("default startup attempted process access")

    def close_handle(self, *_: object) -> None:
        raise AssertionError("default startup owned an unexpected handle")


class WindowsValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.executable = (
            Path(self.temp_dir.name).resolve() / TARGET_EXECUTABLE_NAME
        )
        self.executable.write_bytes(b"synthetic DragonSword executable")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _process(self, process_id: int = 7001) -> ProcessEntry:
        return ProcessEntry(process_id, TARGET_EXECUTABLE_NAME)

    def _module(
        self,
        path: Path | None = None,
        base_address: int | None = 0x140000000,
    ) -> ModuleEntry:
        return ModuleEntry(
            TARGET_EXECUTABLE_NAME,
            path or self.executable,
            base_address,
        )

    def _api(self, **kwargs: object) -> SyntheticWindowsApi:
        return SyntheticWindowsApi(
            self.executable,
            processes=[self._process()],
            modules=[self._module()],
            **kwargs,
        )

    def _profile(self) -> Path:
        profile = Path(self.temp_dir.name) / "profile.json"
        profile.write_text(json.dumps({
            "format_version": 1,
            "label": "User supplied synthetic build",
            "process_name": TARGET_EXECUTABLE_NAME,
            "module_name": TARGET_EXECUTABLE_NAME,
            "executable_size": self.executable.stat().st_size,
            "executable_sha256": hashlib.sha256(
                self.executable.read_bytes()
            ).hexdigest(),
        }), encoding="utf-8")
        return profile

    def test_zero_matching_processes_refuses_and_closes_snapshot_once(self) -> None:
        api = SyntheticWindowsApi(self.executable)
        locator = WindowsExecutableLocator(api)

        with self.assertRaises(ProcessNotFoundError):
            locator.locate(TARGET_EXECUTABLE_NAME, TARGET_EXECUTABLE_NAME)

        self.assertEqual(api.open_calls, [])
        self.assertEqual(len(api.closed_handles), 1)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_one_matching_process_resolves_full_identity_with_approved_mask(self) -> None:
        api = self._api()
        identity = WindowsExecutableLocator(api).locate(
            TARGET_EXECUTABLE_NAME, TARGET_EXECUTABLE_NAME
        )

        self.assertEqual(identity.process_id, 7001)
        self.assertEqual(identity.process_name, TARGET_EXECUTABLE_NAME)
        self.assertEqual(identity.module_name, TARGET_EXECUTABLE_NAME)
        self.assertEqual(identity.path, self.executable)
        self.assertEqual(identity.creation_time, 123456789)
        self.assertEqual(identity.module_base, 0x140000000)
        self.assertEqual(api.open_calls, [(7001, READ_ONLY_PROCESS_ACCESS)])
        self.assertEqual(len(api.closed_handles), 3)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_multiple_matching_processes_are_ambiguous(self) -> None:
        api = SyntheticWindowsApi(
            self.executable,
            processes=[self._process(7001), self._process(7002)],
        )

        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertEqual(session.result.reason, ValidationReason.PROCESS_AMBIGUOUS)
        self.assertEqual(api.open_calls, [])
        self.assertEqual(len(api.closed_handles), 1)

    def test_path_resolution_failure_closes_every_acquired_handle_once(self) -> None:
        api = self._api(path_error=OSError("process disappeared"))

        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertEqual(session.result.state, BuildValidationState.ERROR)
        self.assertEqual(session.result.reason, ValidationReason.UNEXPECTED_FAILURE)
        self.assertEqual(api.open_calls, [(7001, READ_ONLY_PROCESS_ACCESS)])
        self.assertEqual(len(api.closed_handles), 2)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_module_resolution_failure_refuses_and_closes_handles_once(self) -> None:
        api = SyntheticWindowsApi(
            self.executable,
            processes=[self._process()],
            modules=[],
        )

        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertEqual(session.result.reason, ValidationReason.EXECUTABLE_MISSING)
        self.assertEqual(len(api.closed_handles), 3)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_invalid_runtime_module_bases_are_refused_before_retained_access(self) -> None:
        for base_address in (None, 0, -1, 1 << 64):
            with self.subTest(base_address=base_address):
                api = SyntheticWindowsApi(
                    self.executable,
                    processes=[self._process()],
                    modules=[self._module(base_address=base_address)],
                )

                session = validate_build(
                    self._profile(),
                    WindowsExecutableLocator(api),
                    Win32ReadOnlyHandleBackend(api),
                )

                self.assertEqual(
                    session.result.reason,
                    ValidationReason.IDENTITY_MISMATCH,
                )
                self.assertEqual(api.open_calls, [(7001, READ_ONLY_PROCESS_ACCESS)])
                self.assertEqual(api.read_calls, [])
                self.assertEqual(len(api.closed_handles), 3)
                self.assertEqual(
                    len(api.closed_handles),
                    len(set(api.closed_handles)),
                )

    def test_access_denied_is_explicit_and_uses_only_approved_mask(self) -> None:
        denied = OSError("access denied")
        denied.winerror = 5
        api = self._api(open_error=denied)

        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertEqual(session.result.reason, ValidationReason.ACCESS_FAILURE)
        self.assertEqual(api.open_calls, [(7001, READ_ONLY_PROCESS_ACCESS)])
        self.assertEqual(len(api.closed_handles), 1)

    def test_full_validation_owns_and_closes_all_handles_once(self) -> None:
        api = self._api()
        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertTrue(session.result.accepted)
        self.assertEqual(
            api.open_calls,
            [
                (7001, READ_ONLY_PROCESS_ACCESS),
                (7001, READ_ONLY_PROCESS_ACCESS),
            ],
        )
        self.assertEqual(len(api.closed_handles), 5)
        session.close()
        session.close()
        self.assertEqual(len(api.closed_handles), 6)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_non_dragon_sword_profile_identity_is_refused_before_discovery(self) -> None:
        api = self._api()

        with self.assertRaises(ExecutableIdentityError):
            WindowsExecutableLocator(api).locate("Other.exe", "Other.exe")

        self.assertEqual(api.open_calls, [])
        self.assertEqual(api.closed_handles, [])

    def test_wrong_main_module_name_is_directly_refused(self) -> None:
        api = SyntheticWindowsApi(
            self.executable,
            processes=[self._process()],
            modules=[ModuleEntry("WrongModule.exe", self.executable, 0x140000000)],
        )

        with self.assertRaises(ExecutableIdentityError):
            WindowsExecutableLocator(api).locate(
                TARGET_EXECUTABLE_NAME, TARGET_EXECUTABLE_NAME
            )

        self.assertEqual(api.open_calls, [(7001, READ_ONLY_PROCESS_ACCESS)])
        self.assertEqual(len(api.closed_handles), 3)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_module_and_retained_executable_path_mismatch_is_refused(self) -> None:
        other_path = (
            Path(self.temp_dir.name).resolve()
            / "replacement"
            / TARGET_EXECUTABLE_NAME
        )
        api = self._api(query_paths=[other_path])

        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertEqual(session.result.reason, ValidationReason.IDENTITY_MISMATCH)
        self.assertEqual(api.open_calls, [(7001, READ_ONLY_PROCESS_ACCESS)])
        self.assertEqual(len(api.closed_handles), 3)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_pid_reuse_cannot_bind_replacement_process(self) -> None:
        api = SyntheticWindowsApi(
            self.executable,
            processes=[self._process()],
            modules=[self._module()],
            creation_times=[100, 100, 200, 200],
        )

        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertEqual(session.result.reason, ValidationReason.IDENTITY_MISMATCH)
        self.assertFalse(session.result.accepted)
        self.assertIsNone(session.process)
        self.assertEqual(
            api.open_calls,
            [
                (7001, READ_ONLY_PROCESS_ACCESS),
                (7001, READ_ONLY_PROCESS_ACCESS),
            ],
        )
        self.assertEqual(len(api.closed_handles), 5)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_process_exit_before_retained_revalidation_is_refused(self) -> None:
        api = SyntheticWindowsApi(
            self.executable,
            processes=[self._process()],
            modules=[self._module()],
            active_states=[True, True, False],
        )

        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertEqual(session.result.reason, ValidationReason.EXECUTABLE_MISSING)
        self.assertFalse(session.result.accepted)
        self.assertIsNone(session.process)
        self.assertEqual(
            api.open_calls,
            [
                (7001, READ_ONLY_PROCESS_ACCESS),
                (7001, READ_ONLY_PROCESS_ACCESS),
            ],
        )
        self.assertEqual(len(api.closed_handles), 4)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_process_replacement_during_hash_validation_is_refused(self) -> None:
        api = SyntheticWindowsApi(
            self.executable,
            processes=[self._process()],
            modules=[self._module()],
            creation_times=[100, 100, 100, 100, 200, 200],
        )

        session = validate_build(
            self._profile(),
            WindowsExecutableLocator(api),
            Win32ReadOnlyHandleBackend(api),
        )

        self.assertEqual(session.result.reason, ValidationReason.IDENTITY_MISMATCH)
        self.assertFalse(session.result.accepted)
        self.assertIsNone(session.process)
        self.assertEqual(
            api.open_calls,
            [
                (7001, READ_ONLY_PROCESS_ACCESS),
                (7001, READ_ONLY_PROCESS_ACCESS),
            ],
        )
        self.assertEqual(len(api.closed_handles), 6)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_default_startup_performs_no_live_discovery(self) -> None:
        dependency = ExplodingLiveDependency()
        engine = build_engine(
            locator=dependency,
            handle_backend=dependency,
        )
        try:
            snapshot = engine.snapshot()
            self.assertEqual(
                snapshot.memory.build_validation,
                BuildValidationState.NOT_CONNECTED,
            )
            self.assertFalse(snapshot.memory.connected)
            self.assertEqual(
                snapshot.last_event,
                "Application initialized; no game access attempted.",
            )
        finally:
            engine.shutdown()

    def test_opted_in_startup_performs_one_validation_and_exposes_status(self) -> None:
        api = self._api()
        engine = build_leased_engine(
            self._profile(),
            locator=WindowsExecutableLocator(api),
            handle_backend=Win32ReadOnlyHandleBackend(api),
        )
        try:
            snapshot = engine.snapshot()
            self.assertEqual(
                snapshot.memory.build_validation,
                BuildValidationState.VALIDATED,
            )
            self.assertTrue(snapshot.memory.connected)
            self.assertEqual(
                snapshot.last_event,
                "Exact build validated with a read-only process handle; combat "
                "state remains unavailable and no game-memory reads or input occurred.",
            )
            self.assertEqual(
                api.open_calls,
                [
                    (7001, READ_ONLY_PROCESS_ACCESS),
                    (7001, READ_ONLY_PROCESS_ACCESS),
                ],
            )
            self.assertEqual(api.read_calls, [])
        finally:
            engine.shutdown()
        self.assertEqual(len(api.closed_handles), 6)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_cli_build_profile_is_explicit_and_optional(self) -> None:
        self.assertIsNone(parse_args([]).build_profile)
        self.assertFalse(parse_args([]).verify_read_path)
        self.assertFalse(parse_args([]).observe_active_slot)
        self.assertIsNone(parse_args([]).observation_profile)
        self.assertEqual(
            parse_args(["--build-profile", "profile.json"]).build_profile,
            Path("profile.json"),
        )
        self.assertTrue(parse_args([
            "--build-profile",
            "profile.json",
            "--verify-read-path",
        ]).verify_read_path)

    def test_cli_active_slot_observation_requires_every_explicit_gate(self) -> None:
        args = parse_args([
            "--build-profile",
            "build.json",
            "--verify-read-path",
            "--observation-profile",
            "profiles/user/active-slot.json",
            "--observe-active-slot",
        ])
        self.assertTrue(args.observe_active_slot)
        self.assertEqual(
            args.observation_profile,
            Path("profiles/user/active-slot.json"),
        )

        invalid_commands = (
            ["--observe-active-slot"],
            ["--build-profile", "build.json", "--observe-active-slot"],
            [
                "--build-profile",
                "build.json",
                "--verify-read-path",
                "--observe-active-slot",
            ],
            ["--observation-profile", "observation.json"],
        )
        for command in invalid_commands:
            with self.subTest(command=command), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    parse_args(command)
                self.assertEqual(raised.exception.code, 2)

    def test_cli_read_path_verification_requires_profile(self) -> None:
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                parse_args(["--verify-read-path"])
        self.assertEqual(raised.exception.code, 2)

    def test_opted_in_read_path_verification_reads_mz_once_and_closes_once(self) -> None:
        api = self._api(read_payload=b"MZ")
        engine = build_leased_engine(
            self._profile(),
            verify_read_path_requested=True,
            locator=WindowsExecutableLocator(api),
            handle_backend=Win32ReadOnlyHandleBackend(api),
        )
        try:
            snapshot = engine.snapshot()
            self.assertEqual(
                snapshot.memory.read_path_verification,
                ReadPathVerificationState.VERIFIED,
            )
            self.assertFalse(snapshot.memory.state_available)
            self.assertFalse(snapshot.input_available)
            self.assertEqual(len(api.read_calls), 1)
            self.assertEqual(api.read_calls[0][1:], (0x140000000, 2))
            self.assertNotIn("0x", snapshot.memory.read_path_detail)
            self.assertNotIn("MZ", snapshot.memory.read_path_detail)
        finally:
            engine.shutdown()
        self.assertEqual(len(api.closed_handles), 6)
        self.assertEqual(len(api.closed_handles), len(set(api.closed_handles)))

    def test_unsupported_operating_system_refuses_backend_creation(self) -> None:
        with self.assertRaises(UnsupportedOperatingSystemError):
            create_windows_backends("linux")

    def test_backend_refuses_any_other_access_mask(self) -> None:
        api = self._api()

        with self.assertRaises(ProcessAccessError):
            Win32ReadOnlyHandleBackend(api).open_process(7001, 0xFFFF)

        self.assertEqual(api.open_calls, [])


if __name__ == "__main__":
    unittest.main()
