"""Injected Win32 discovery and least-privilege read-only process backend."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import sys
from typing import Iterable, Protocol

from dragonsword_accessibility.memory.build_validation import (
    AmbiguousProcessError,
    ExecutableIdentity,
    ExecutableIdentityError,
    ExecutableNotFoundError,
    ProcessNotFoundError,
    UnsupportedOperatingSystemError,
)
from dragonsword_accessibility.memory.process import (
    PROCESS_QUERY_LIMITED_INFORMATION,
    PROCESS_VM_READ,
    READ_ONLY_PROCESS_ACCESS,
    ProcessAccessError,
    ProcessIdentity,
    ReadOnlyHandleBackend,
)


TARGET_EXECUTABLE_NAME = "DSClient-Win64-Shipping.exe"
TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
ERROR_ACCESS_DENIED = 5
ERROR_NO_MORE_FILES = 18
STILL_ACTIVE = 259
MAX_PATH = 260
MAX_MODULE_NAME32 = 255


@dataclass(frozen=True)
class ProcessEntry:
    process_id: int
    name: str


@dataclass(frozen=True)
class ModuleEntry:
    name: str
    path: Path
    base_address: int | None


@dataclass(frozen=True)
class _BoundIdentity:
    creation_time: int
    path: Path
    main_module: ModuleEntry


class WindowsApi(Protocol):
    """Narrow injectable boundary around the Win32 calls used in this milestone."""

    def create_process_snapshot(self) -> object: ...

    def process_entries(self, snapshot: object) -> Iterable[ProcessEntry]: ...

    def create_module_snapshot(self, process_id: int) -> object: ...

    def module_entries(self, snapshot: object) -> Iterable[ModuleEntry]: ...

    def open_process(self, process_id: int, desired_access: int) -> object: ...

    def query_full_process_image_name(self, process: object) -> Path: ...

    def process_creation_time(self, process: object) -> int: ...

    def is_process_active(self, process: object) -> bool: ...

    def read_process_memory(
        self, process: object, address: int, length: int
    ) -> bytes: ...

    def close_handle(self, handle: object) -> None: ...


class _OwnedWindowsHandle:
    """Close one injected Win32 handle at most once, including on exceptions."""

    def __init__(self, api: WindowsApi, handle: object) -> None:
        self._api = api
        self._handle: object | None = handle

    def __enter__(self) -> object:
        if self._handle is None:
            raise RuntimeError("Win32 handle is already closed.")
        return self._handle

    def __exit__(self, *_: object) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        self._api.close_handle(handle)


class WindowsExecutableLocator:
    """Locate exactly one DragonSword process and verify its main module."""

    def __init__(self, api: WindowsApi) -> None:
        self._api = api

    def locate(self, process_name: str, module_name: str) -> ExecutableIdentity:
        if (
            process_name.casefold() != TARGET_EXECUTABLE_NAME.casefold()
            or module_name.casefold() != TARGET_EXECUTABLE_NAME.casefold()
        ):
            raise ExecutableIdentityError(
                "Live validation accepts only "
                f"{TARGET_EXECUTABLE_NAME} as both process and main module."
            )

        with _OwnedWindowsHandle(
            self._api, self._api.create_process_snapshot()
        ) as snapshot:
            matches = [
                entry
                for entry in self._api.process_entries(snapshot)
                if entry.name.casefold() == TARGET_EXECUTABLE_NAME.casefold()
            ]

        if not matches:
            raise ProcessNotFoundError(f"{TARGET_EXECUTABLE_NAME} is not running.")
        if len(matches) != 1:
            raise AmbiguousProcessError(
                f"Found {len(matches)} matching {TARGET_EXECUTABLE_NAME} processes."
            )

        process = matches[0]
        try:
            process_handle = self._api.open_process(
                process.process_id, READ_ONLY_PROCESS_ACCESS
            )
            with _OwnedWindowsHandle(self._api, process_handle) as handle:
                bound = _read_bound_identity(self._api, process.process_id, handle)
        except OSError as exc:
            if getattr(exc, "winerror", None) == ERROR_ACCESS_DENIED:
                raise ProcessAccessError(
                    f"Access denied resolving modules for process {process.process_id}."
                ) from exc
            raise

        if (
            process.name.casefold() != TARGET_EXECUTABLE_NAME.casefold()
            or bound.main_module.name.casefold() != TARGET_EXECUTABLE_NAME.casefold()
            or bound.path.name.casefold() != TARGET_EXECUTABLE_NAME.casefold()
            or _normalized_path(bound.main_module.path)
            != _normalized_path(bound.path)
            or not _valid_module_base(bound.main_module.base_address)
        ):
            raise ExecutableIdentityError(
                "Resolved process name or main-module identity does not match "
                "the required DragonSword executable."
            )

        return ExecutableIdentity(
            process_id=process.process_id,
            process_name=process.name,
            module_name=bound.main_module.name,
            path=bound.path,
            creation_time=bound.creation_time,
            module_base=bound.main_module.base_address,
        )


class Win32ReadOnlyHandleBackend(ReadOnlyHandleBackend):
    """Open only the access mask approved for read-only validation."""

    def __init__(self, api: WindowsApi) -> None:
        self._api = api

    def open_process(self, process_id: int, desired_access: int) -> object:
        if desired_access != PROCESS_VM_READ | PROCESS_QUERY_LIMITED_INFORMATION:
            raise ProcessAccessError("Refused non-approved process access mask.")
        try:
            return self._api.open_process(process_id, desired_access)
        except OSError as exc:
            if getattr(exc, "winerror", None) == ERROR_ACCESS_DENIED:
                raise ProcessAccessError(
                    f"Access denied opening process {process_id}."
                ) from exc
            raise

    def verify_identity(
        self,
        process_id: int,
        handle: object,
        identity: ProcessIdentity,
    ) -> None:
        """Verify the discovered identity while the retained handle is bound."""

        if process_id != identity.process_id:
            raise ExecutableIdentityError(
                "Retained process identifier differs from discovered identity."
            )
        try:
            bound = _read_bound_identity(self._api, process_id, handle)
        except OSError as exc:
            if getattr(exc, "winerror", None) == ERROR_ACCESS_DENIED:
                raise ProcessAccessError(
                    f"Access denied revalidating process {process_id}."
                ) from exc
            raise

        expected_path = _normalized_path(identity.path)
        if (
            identity.creation_time is None
            or bound.creation_time != identity.creation_time
            or bound.path.name.casefold() != identity.process_name.casefold()
            or bound.main_module.name.casefold() != identity.module_name.casefold()
            or _normalized_path(bound.path) != expected_path
            or _normalized_path(bound.main_module.path) != expected_path
            or not _valid_module_base(bound.main_module.base_address)
            or bound.main_module.base_address != identity.module_base
        ):
            raise ExecutableIdentityError(
                "Retained process executable or main-module identity changed "
                "during validation."
            )

    def close_handle(self, handle: object) -> None:
        self._api.close_handle(handle)

    def read_process_memory(
        self, handle: object, address: int, length: int
    ) -> bytes:
        return self._api.read_process_memory(handle, address, length)


def create_windows_backends(
    platform: str | None = None,
) -> tuple[WindowsExecutableLocator, Win32ReadOnlyHandleBackend]:
    """Create production backends, refusing before any Win32 call off Windows."""

    if (platform or sys.platform) != "win32":
        raise UnsupportedOperatingSystemError(
            "Live build validation is supported only on Windows."
        )
    api = CtypesWindowsApi()
    return WindowsExecutableLocator(api), Win32ReadOnlyHandleBackend(api)


def _normalized_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _valid_module_base(module_base: object) -> bool:
    return (
        isinstance(module_base, int)
        and not isinstance(module_base, bool)
        and 0 < module_base <= (1 << 64) - 1
    )


def _read_bound_identity(
    api: WindowsApi,
    process_id: int,
    handle: object,
) -> _BoundIdentity:
    """Read stable identity facts while a specific process object is held."""

    if not api.is_process_active(handle):
        raise ExecutableNotFoundError(
            f"Process {process_id} exited during validation."
        )
    creation_before = api.process_creation_time(handle)
    path_before = api.query_full_process_image_name(handle)
    with _OwnedWindowsHandle(
        api, api.create_module_snapshot(process_id)
    ) as module_snapshot:
        modules = list(api.module_entries(module_snapshot))
    path_after = api.query_full_process_image_name(handle)
    creation_after = api.process_creation_time(handle)
    if not api.is_process_active(handle):
        raise ExecutableNotFoundError(
            f"Process {process_id} exited during validation."
        )
    if not modules:
        raise ExecutableNotFoundError(
            f"Main module for process {process_id} is unavailable."
        )
    if (
        creation_before <= 0
        or creation_before != creation_after
        or not path_before.is_absolute()
        or _normalized_path(path_before) != _normalized_path(path_after)
    ):
        raise ExecutableIdentityError(
            "Process instance or executable path changed during validation."
        )
    return _BoundIdentity(creation_after, path_after, modules[0])


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


class _MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.POINTER(wintypes.BYTE)),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", wintypes.HMODULE),
        ("szModule", wintypes.WCHAR * (MAX_MODULE_NAME32 + 1)),
        ("szExePath", wintypes.WCHAR * MAX_PATH),
    ]


class CtypesWindowsApi:
    """Minimal ctypes implementation for discovery and read-only memory."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise UnsupportedOperatingSystemError(
                "Live build validation is supported only on Windows."
            )
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_signatures()

    def _configure_signatures(self) -> None:
        kernel32 = self._kernel32
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)
        ]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)
        ]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.Module32FirstW.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)
        ]
        kernel32.Module32FirstW.restype = wintypes.BOOL
        kernel32.Module32NextW.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)
        ]
        kernel32.Module32NextW.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.ReadProcessMemory.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        kernel32.ReadProcessMemory.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

    def create_process_snapshot(self) -> object:
        return self._create_snapshot(TH32CS_SNAPPROCESS, 0)

    def process_entries(self, snapshot: object) -> Iterable[ProcessEntry]:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ctypes.set_last_error(0)
        if not self._kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            if ctypes.get_last_error() == ERROR_NO_MORE_FILES:
                return
            self._raise_last_error()
        while True:
            yield ProcessEntry(int(entry.th32ProcessID), entry.szExeFile)
            ctypes.set_last_error(0)
            if not self._kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                if ctypes.get_last_error() != ERROR_NO_MORE_FILES:
                    self._raise_last_error()
                break

    def create_module_snapshot(self, process_id: int) -> object:
        return self._create_snapshot(
            TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, process_id
        )

    def module_entries(self, snapshot: object) -> Iterable[ModuleEntry]:
        entry = _MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ctypes.set_last_error(0)
        if not self._kernel32.Module32FirstW(snapshot, ctypes.byref(entry)):
            if ctypes.get_last_error() == ERROR_NO_MORE_FILES:
                return
            self._raise_last_error()
        while True:
            base_address = ctypes.cast(entry.modBaseAddr, ctypes.c_void_p).value
            yield ModuleEntry(entry.szModule, Path(entry.szExePath), base_address)
            ctypes.set_last_error(0)
            if not self._kernel32.Module32NextW(snapshot, ctypes.byref(entry)):
                if ctypes.get_last_error() != ERROR_NO_MORE_FILES:
                    self._raise_last_error()
                break

    def open_process(self, process_id: int, desired_access: int) -> object:
        handle = self._kernel32.OpenProcess(desired_access, False, process_id)
        if not handle:
            self._raise_last_error()
        return handle

    def query_full_process_image_name(self, process: object) -> Path:
        capacity = 32768
        buffer = ctypes.create_unicode_buffer(capacity)
        length = wintypes.DWORD(capacity)
        if not self._kernel32.QueryFullProcessImageNameW(
            process, 0, buffer, ctypes.byref(length)
        ):
            self._raise_last_error()
        return Path(buffer.value)

    def process_creation_time(self, process: object) -> int:
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        if not self._kernel32.GetProcessTimes(
            process,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            self._raise_last_error()
        return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)

    def is_process_active(self, process: object) -> bool:
        exit_code = wintypes.DWORD()
        if not self._kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code)):
            self._raise_last_error()
        return exit_code.value == STILL_ACTIVE

    def read_process_memory(
        self, process: object, address: int, length: int
    ) -> bytes:
        buffer = (ctypes.c_ubyte * length)()
        bytes_read = ctypes.c_size_t()
        ctypes.set_last_error(0)
        if not self._kernel32.ReadProcessMemory(
            process,
            ctypes.c_void_p(address),
            buffer,
            length,
            ctypes.byref(bytes_read),
        ):
            self._raise_last_error()
        return bytes(buffer[: bytes_read.value])

    def close_handle(self, handle: object) -> None:
        if not self._kernel32.CloseHandle(handle):
            self._raise_last_error()

    def _create_snapshot(self, flags: int, process_id: int) -> object:
        handle = self._kernel32.CreateToolhelp32Snapshot(flags, process_id)
        if handle == wintypes.HANDLE(-1).value:
            self._raise_last_error()
        return handle

    @staticmethod
    def _raise_last_error() -> None:
        raise ctypes.WinError(ctypes.get_last_error())
