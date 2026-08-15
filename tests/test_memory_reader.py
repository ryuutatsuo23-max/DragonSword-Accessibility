from __future__ import annotations

from pathlib import Path
import unittest

from dragonsword_accessibility.memory.build_validation import (
    BuildValidationResult,
    BuildValidationSession,
    ExecutableIdentity,
    ValidationReason,
)
from dragonsword_accessibility.memory.process import OwnedReadOnlyProcess
from dragonsword_accessibility.memory.read_path import (
    ReadPathVerificationReason,
    verify_read_path,
)
from dragonsword_accessibility.memory.reader import (
    MAX_ADDRESS,
    MAX_READ_LENGTH,
    MemoryReadReason,
    MemoryReadState,
    ValidatedProcessMemoryReader,
)
from dragonsword_accessibility.models import (
    BuildValidationState,
    ReadPathVerificationState,
)


class SyntheticReadBackend:
    def __init__(
        self,
        *,
        payload: bytes = b"",
        read_error: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.read_error = read_error
        self.read_calls: list[tuple[object, int, int]] = []
        self.closed_handles: list[object] = []
        self.handle = object()

    def open_process(self, process_id: int, desired_access: int) -> object:
        return self.handle

    def verify_identity(
        self, process_id: int, handle: object, identity: ExecutableIdentity
    ) -> None:
        return None

    def read_process_memory(
        self, handle: object, address: int, length: int
    ) -> bytes:
        self.read_calls.append((handle, address, length))
        if self.read_error is not None:
            raise self.read_error
        return self.payload

    def close_handle(self, handle: object) -> None:
        self.closed_handles.append(handle)


class MemoryReaderTests(unittest.TestCase):
    def _reader(
        self,
        backend: SyntheticReadBackend,
        *,
        accepted: bool = True,
        module_base: int | None = 0x140000000,
    ) -> tuple[ValidatedProcessMemoryReader, BuildValidationSession]:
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
            detail="Synthetic validation result.",
            identity=ExecutableIdentity(
                process_id=4242,
                process_name="Synthetic.exe",
                module_name="Synthetic.exe",
                path=Path("Synthetic.exe"),
                module_base=module_base,
            ),
        )
        session = BuildValidationSession(result, process)
        return ValidatedProcessMemoryReader(session), session

    def test_exact_byte_read_succeeds(self) -> None:
        backend = SyntheticReadBackend(payload=b"\x10\x20\x30\x40")
        reader, session = self._reader(backend)
        try:
            result = reader.read(0x1000, 4)
            self.assertEqual(result.state, MemoryReadState.SUCCESS)
            self.assertEqual(result.reason, MemoryReadReason.EXACT_READ)
            self.assertEqual(result.data, b"\x10\x20\x30\x40")
            self.assertEqual(backend.read_calls, [(backend.handle, 0x1000, 4)])
        finally:
            session.close()

    def test_null_address_is_refused_without_backend_call(self) -> None:
        backend = SyntheticReadBackend()
        reader, session = self._reader(backend)
        try:
            result = reader.read(0, 4)
            self.assertEqual(result.state, MemoryReadState.REFUSED)
            self.assertEqual(result.reason, MemoryReadReason.NULL_ADDRESS)
            self.assertEqual(backend.read_calls, [])
        finally:
            session.close()

    def test_oversized_read_is_refused_without_backend_call(self) -> None:
        backend = SyntheticReadBackend()
        reader, session = self._reader(backend)
        try:
            result = reader.read(0x1000, MAX_READ_LENGTH + 1)
            self.assertEqual(result.reason, MemoryReadReason.READ_TOO_LARGE)
            self.assertEqual(backend.read_calls, [])
        finally:
            session.close()

    def test_overflowing_range_is_refused_without_backend_call(self) -> None:
        backend = SyntheticReadBackend()
        reader, session = self._reader(backend)
        try:
            result = reader.read(MAX_ADDRESS, 2)
            self.assertEqual(result.reason, MemoryReadReason.RANGE_OVERFLOW)
            self.assertEqual(backend.read_calls, [])
        finally:
            session.close()

    def test_zero_and_negative_lengths_are_refused(self) -> None:
        backend = SyntheticReadBackend()
        reader, session = self._reader(backend)
        try:
            for length in (0, -1):
                with self.subTest(length=length):
                    result = reader.read(0x1000, length)
                    self.assertEqual(result.reason, MemoryReadReason.INVALID_LENGTH)
            self.assertEqual(backend.read_calls, [])
        finally:
            session.close()

    def test_invalid_unsigned_64_bit_addresses_are_refused(self) -> None:
        backend = SyntheticReadBackend()
        reader, session = self._reader(backend)
        try:
            for address in (-1, MAX_ADDRESS + 1):
                with self.subTest(address=address):
                    result = reader.read(address, 1)
                    self.assertEqual(result.reason, MemoryReadReason.INVALID_ADDRESS)
            self.assertEqual(backend.read_calls, [])
        finally:
            session.close()

    def test_partial_read_is_typed_error(self) -> None:
        backend = SyntheticReadBackend(payload=b"\x10\x20")
        reader, session = self._reader(backend)
        try:
            result = reader.read(0x1000, 4)
            self.assertEqual(result.state, MemoryReadState.ERROR)
            self.assertEqual(result.reason, MemoryReadReason.PARTIAL_READ)
            self.assertEqual(result.data, b"")
        finally:
            session.close()

    def test_closed_handle_is_refused_and_session_remains_only_owner(self) -> None:
        backend = SyntheticReadBackend(payload=b"\x10")
        reader, session = self._reader(backend)
        session.close()
        session.close()

        result = reader.read(0x1000, 1)

        self.assertEqual(result.state, MemoryReadState.REFUSED)
        self.assertEqual(result.reason, MemoryReadReason.HANDLE_UNAVAILABLE)
        self.assertEqual(backend.read_calls, [])
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_backend_failure_is_typed_error_without_exception_leak(self) -> None:
        backend = SyntheticReadBackend(read_error=OSError("synthetic Win32 failure"))
        reader, session = self._reader(backend)
        try:
            result = reader.read(0x1000, 4)
            self.assertEqual(result.state, MemoryReadState.ERROR)
            self.assertEqual(result.reason, MemoryReadReason.BACKEND_FAILURE)
            self.assertNotIn("synthetic Win32 failure", result.detail)
        finally:
            session.close()

    def test_unvalidated_build_is_refused_before_backend_call(self) -> None:
        backend = SyntheticReadBackend(payload=b"\x10")
        reader, session = self._reader(backend, accepted=False)
        try:
            result = reader.read(0x1000, 1)
            self.assertEqual(result.state, MemoryReadState.REFUSED)
            self.assertEqual(result.reason, MemoryReadReason.BUILD_NOT_VALIDATED)
            self.assertEqual(backend.read_calls, [])
        finally:
            session.close()

    def test_read_path_exact_mz_success_reads_once_at_trusted_base(self) -> None:
        backend = SyntheticReadBackend(payload=b"MZ")
        _, session = self._reader(backend)
        try:
            result = verify_read_path(session)
            self.assertEqual(result.state, ReadPathVerificationState.VERIFIED)
            self.assertEqual(result.reason, ReadPathVerificationReason.PE_SIGNATURE_MATCH)
            self.assertEqual(
                backend.read_calls,
                [(backend.handle, 0x140000000, 2)],
            )
            self.assertNotIn("0x", result.detail)
            self.assertNotIn("MZ", result.detail)
        finally:
            session.close()
        self.assertEqual(backend.closed_handles, [backend.handle])

    def test_read_path_non_mz_is_typed_refusal_without_byte_disclosure(self) -> None:
        backend = SyntheticReadBackend(payload=b"ZZ")
        _, session = self._reader(backend)
        try:
            result = verify_read_path(session)
            self.assertEqual(result.state, ReadPathVerificationState.REFUSED)
            self.assertEqual(result.reason, ReadPathVerificationReason.SIGNATURE_MISMATCH)
            self.assertEqual(len(backend.read_calls), 1)
            self.assertNotIn("ZZ", result.detail)
        finally:
            session.close()

    def test_read_path_partial_read_is_typed_backend_failure(self) -> None:
        backend = SyntheticReadBackend(payload=b"M")
        _, session = self._reader(backend)
        try:
            result = verify_read_path(session)
            self.assertEqual(result.state, ReadPathVerificationState.ERROR)
            self.assertEqual(result.reason, ReadPathVerificationReason.READ_FAILURE)
            self.assertEqual(len(backend.read_calls), 1)
        finally:
            session.close()

    def test_read_path_backend_exception_is_typed_error(self) -> None:
        backend = SyntheticReadBackend(read_error=OSError("synthetic backend detail"))
        _, session = self._reader(backend)
        try:
            result = verify_read_path(session)
            self.assertEqual(result.state, ReadPathVerificationState.ERROR)
            self.assertEqual(result.reason, ReadPathVerificationReason.READ_FAILURE)
            self.assertEqual(len(backend.read_calls), 1)
            self.assertNotIn("synthetic backend detail", result.detail)
        finally:
            session.close()

    def test_read_path_invalid_or_missing_module_base_refuses_without_read(self) -> None:
        for module_base in (None, 0, -1, MAX_ADDRESS + 1, True):
            with self.subTest(module_base=module_base):
                backend = SyntheticReadBackend(payload=b"MZ")
                _, session = self._reader(backend, module_base=module_base)
                try:
                    result = verify_read_path(session)
                    self.assertEqual(result.state, ReadPathVerificationState.REFUSED)
                    self.assertEqual(
                        result.reason,
                        ReadPathVerificationReason.MODULE_BASE_UNAVAILABLE,
                    )
                    self.assertEqual(backend.read_calls, [])
                finally:
                    session.close()

    def test_read_path_closed_or_unvalidated_session_refuses_without_read(self) -> None:
        backend = SyntheticReadBackend(payload=b"MZ")
        _, unvalidated = self._reader(backend, accepted=False)
        try:
            result = verify_read_path(unvalidated)
            self.assertEqual(result.state, ReadPathVerificationState.REFUSED)
            self.assertEqual(
                result.reason,
                ReadPathVerificationReason.BUILD_NOT_VALIDATED,
            )
            self.assertEqual(backend.read_calls, [])
        finally:
            unvalidated.close()

        closed_backend = SyntheticReadBackend(payload=b"MZ")
        _, closed = self._reader(closed_backend)
        closed.close()
        closed.close()
        result = verify_read_path(closed)
        self.assertEqual(result.state, ReadPathVerificationState.REFUSED)
        self.assertEqual(result.reason, ReadPathVerificationReason.HANDLE_UNAVAILABLE)
        self.assertEqual(closed_backend.read_calls, [])
        self.assertEqual(closed_backend.closed_handles, [closed_backend.handle])


if __name__ == "__main__":
    unittest.main()
