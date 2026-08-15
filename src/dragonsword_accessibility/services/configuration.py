"""Strict user-local persistence for safe interface preferences."""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
from typing import Protocol

from PySide6.QtCore import QIODevice, QSaveFile, QStandardPaths

from dragonsword_accessibility.models import (
    ConfigurationResult,
    ConfigurationStatus,
    InterfaceColorScheme,
    InterfacePreferences,
    InterfaceTextScale,
)


SCHEMA_VERSION = 1
SETTINGS_FILENAME = "settings.json"


class _AtomicSaveFile(Protocol):
    def setDirectWriteFallback(self, enabled: bool) -> None: ...

    def open(self, mode: QIODevice.OpenModeFlag) -> bool: ...

    def write(self, data: bytes) -> int: ...

    def commit(self) -> bool: ...

    def cancelWriting(self) -> None: ...


class _DuplicateFieldError(ValueError):
    pass


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateFieldError
        result[key] = value
    return result


def _decode_preferences(text: str) -> InterfacePreferences:
    root = json.loads(text, object_pairs_hook=_strict_object)
    if not isinstance(root, dict) or set(root) != {"schema_version", "ui"}:
        raise ValueError
    if (
        type(root["schema_version"]) is not int
        or root["schema_version"] != SCHEMA_VERSION
    ):
        raise ValueError
    ui = root["ui"]
    if not isinstance(ui, dict) or set(ui) != {
        "text_scale_percent",
        "color_scheme",
    }:
        raise ValueError
    scale_value = ui["text_scale_percent"]
    scheme_value = ui["color_scheme"]
    if type(scale_value) is not int or type(scheme_value) is not str:
        raise ValueError
    try:
        scale = InterfaceTextScale(scale_value)
        scheme = InterfaceColorScheme(scheme_value)
    except ValueError as exc:
        raise ValueError from exc
    return InterfacePreferences(scale, scheme)


def _encode_preferences(preferences: InterfacePreferences) -> bytes:
    document = {
        "schema_version": SCHEMA_VERSION,
        "ui": {
            "text_scale_percent": preferences.text_scale.value,
            "color_scheme": preferences.color_scheme.value,
        },
    }
    return (json.dumps(document, indent=2) + "\n").encode("utf-8")


class ConfigurationService:
    """Load and atomically save only the supported version-one schema."""

    def __init__(
        self,
        configuration_directory: Path | None = None,
        *,
        save_file_factory: Callable[[str], _AtomicSaveFile] = QSaveFile,
        standard_path_provider: Callable[[QStandardPaths.StandardLocation], str] = (
            QStandardPaths.writableLocation
        ),
    ) -> None:
        self._configuration_directory = configuration_directory
        self._save_file_factory = save_file_factory
        self._standard_path_provider = standard_path_provider

    def load(self) -> ConfigurationResult:
        try:
            path = self._settings_path()
            if path is None:
                raise OSError
            if not path.exists():
                return ConfigurationResult(
                    InterfacePreferences(), ConfigurationStatus.DEFAULTS_MISSING
                )
            preferences = _decode_preferences(path.read_text(encoding="utf-8"))
        except Exception:
            return ConfigurationResult(
                InterfacePreferences(), ConfigurationStatus.DEFAULTS_INVALID
            )
        return ConfigurationResult(preferences, ConfigurationStatus.LOADED)

    def save(self, preferences: InterfacePreferences) -> ConfigurationResult:
        save_file: _AtomicSaveFile | None = None
        try:
            path = self._settings_path()
            if path is None:
                raise OSError
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = _encode_preferences(preferences)
            save_file = self._save_file_factory(str(path))
            save_file.setDirectWriteFallback(False)
            if not save_file.open(QIODevice.OpenModeFlag.WriteOnly):
                raise OSError
            if save_file.write(payload) != len(payload):
                raise OSError
            if not save_file.commit():
                raise OSError
        except Exception:
            if save_file is not None:
                try:
                    save_file.cancelWriting()
                except Exception:
                    pass
            return ConfigurationResult(
                preferences, ConfigurationStatus.SAVE_FAILED_PRESERVED
            )
        return ConfigurationResult(preferences, ConfigurationStatus.SAVED)

    def _settings_path(self) -> Path | None:
        if self._configuration_directory is not None:
            directory = self._configuration_directory
        else:
            value = self._standard_path_provider(
                QStandardPaths.StandardLocation.AppConfigLocation
            )
            if not value:
                return None
            directory = Path(value)
        return directory / SETTINGS_FILENAME
