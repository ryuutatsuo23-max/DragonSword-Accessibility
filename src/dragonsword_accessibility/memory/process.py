"""Owned, read-only process-handle contract.

This module deliberately exposes no write operation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol


PROCESS_VM_READ = 0x0010
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
READ_ONLY_PROCESS_ACCESS = PROCESS_VM_READ | PROCESS_QUERY_LIMITED_INFORMATION


class ProcessAccessError(RuntimeError):
    """Raised when a read-only process handle cannot be acquired."""


class ProcessIdentity(Protocol):
    process_id: int
    process_name: str
    module_name: str
    path: Path
    creation_time: int | None
    module_base: int | None


class ReadOnlyHandleBackend(Protocol):
    """Narrow platform boundary used by the owned-handle wrapper."""

    def open_process(self, process_id: int, desired_access: int) -> object: ...

    def verify_identity(
        self,
        process_id: int,
        handle: object,
        identity: ProcessIdentity,
    ) -> None: ...

    def read_process_memory(
        self, handle: object, address: int, length: int
    ) -> bytes: ...

    def close_handle(self, handle: object) -> None: ...


class OwnedReadOnlyProcess:
    """Own exactly one least-privilege process handle and close it once."""

    def __init__(
        self,
        backend: ReadOnlyHandleBackend,
        process_id: int,
        handle: object,
    ) -> None:
        self._backend = backend
        self.process_id = process_id
        self._handle: object | None = handle

    @classmethod
    def open(
        cls, backend: ReadOnlyHandleBackend, process_id: int
    ) -> "OwnedReadOnlyProcess":
        if process_id <= 0:
            raise ProcessAccessError("Process identifier must be positive.")
        try:
            handle = backend.open_process(process_id, READ_ONLY_PROCESS_ACCESS)
        except ProcessAccessError:
            raise
        except Exception as exc:
            raise ProcessAccessError(f"Read-only process access failed: {exc}") from exc
        if handle is None:
            raise ProcessAccessError("Read-only process access returned no handle.")
        return cls(backend, process_id, handle)

    @property
    def closed(self) -> bool:
        return self._handle is None

    def verify_identity(self, identity: ProcessIdentity) -> None:
        """Revalidate identity through this retained process handle."""

        handle = self._handle
        if handle is None:
            raise ProcessAccessError("Process handle is already closed.")
        self._backend.verify_identity(self.process_id, handle, identity)

    def _read_memory(self, address: int, length: int) -> bytes:
        """Delegate one read without exposing the owned native handle.

        Parameter validation and typed error conversion belong to the public
        memory-reader contract. This private bridge exists only so that reader
        implementations can borrow the validated handle without owning it.
        """

        handle = self._handle
        if handle is None:
            raise ProcessAccessError("Process handle is already closed.")
        return self._backend.read_process_memory(handle, address, length)

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        self._backend.close_handle(handle)

    def __enter__(self) -> "OwnedReadOnlyProcess":
        if self.closed:
            raise ProcessAccessError("Process handle is already closed.")
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
