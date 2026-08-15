"""Accessible normal Settings window and narrow interface theming."""

from __future__ import annotations

from collections.abc import Callable
from types import MappingProxyType

from PySide6.QtCore import Qt
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from dragonsword_accessibility.models import (
    ConfigurationStatus,
    InterfaceColorScheme,
    InterfacePreferences,
    InterfaceTextScale,
)
from dragonsword_accessibility.services.configuration import ConfigurationService


READINESS_MESSAGE = (
    "Gameplay assistance is not available in this build. Automation and game "
    "input remain disabled."
)

TEXT_SCALE_LABELS = MappingProxyType({
    InterfaceTextScale.DEFAULT: "100% — Default",
    InterfaceTextScale.LARGE: "125% — Large",
    InterfaceTextScale.EXTRA_LARGE: "150% — Extra large",
})
COLOR_SCHEME_LABELS = MappingProxyType({
    InterfaceColorScheme.SYSTEM: "System colors",
    InterfaceColorScheme.HIGH_CONTRAST_DARK: "High-contrast dark",
})
HIGH_CONTRAST_DARK_TOKENS = MappingProxyType({
    "background": "#0b0d10",
    "surface": "#171b21",
    "text": "#ffffff",
    "muted_text": "#c7d0dc",
    "control": "#242b35",
    "control_border": "#aebed1",
    "disabled_background": "#303640",
    "disabled_text": "#a7b0bc",
    "selection": "#1f6feb",
    "selection_text": "#ffffff",
    "focus": "#ffd84d",
    "readiness_border": "#ffcf66",
})


def interface_stylesheet(preferences: InterfacePreferences) -> str:
    scale = preferences.text_scale.value / 100
    base_size = round(14 * scale)
    title_size = round(26 * scale)
    sizing = f"""
        QWidget {{ font-size: {base_size}px; }}
        QLabel#title {{ font-size: {title_size}px; font-weight: 700; }}
        QLabel#readiness {{ font-weight: 700; padding: 12px; }}
        QLabel#eventHeading {{ font-weight: 700; }}
        QLabel#hotkeys {{ font-family: Consolas; }}
        QGroupBox {{ margin-top: 12px; padding: 12px; font-weight: 600; }}
        QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px; }}
        QPushButton, QComboBox {{ padding: 7px 10px; }}
    """
    if preferences.color_scheme is InterfaceColorScheme.SYSTEM:
        return sizing
    token = HIGH_CONTRAST_DARK_TOKENS
    return sizing + f"""
        QWidget {{ background-color: {token['background']}; color: {token['text']}; }}
        QLabel#subtitle, QLabel#hotkeys {{ color: {token['muted_text']}; }}
        QGroupBox {{
            background-color: {token['surface']};
            border: 2px solid {token['control_border']};
        }}
        QLabel#readiness {{
            background-color: {token['surface']};
            border: 2px solid {token['readiness_border']};
        }}
        QComboBox, QPushButton {{
            background-color: {token['control']};
            color: {token['text']};
            border: 2px solid {token['control_border']};
        }}
        QComboBox:focus, QPushButton:focus {{ border: 3px solid {token['focus']}; }}
        QComboBox:disabled, QPushButton:disabled {{
            background-color: {token['disabled_background']};
            color: {token['disabled_text']};
        }}
        QComboBox QAbstractItemView {{
            background-color: {token['surface']};
            color: {token['text']};
            selection-background-color: {token['selection']};
            selection-color: {token['selection_text']};
        }}
        QFrame#eventFrame {{ background-color: {token['surface']}; }}
        QLabel#eventHeading {{ color: {token['focus']}; }}
        QLabel#globalInstructions {{ color: {token['readiness_border']}; }}
    """


def apply_interface_preferences(
    window: QWidget, preferences: InterfacePreferences
) -> None:
    window.setStyleSheet(interface_stylesheet(preferences))


class SettingsWindow(QMainWindow):
    def __init__(
        self,
        configuration: ConfigurationService,
        initial_preferences: InterfacePreferences,
        *,
        request_toggle: Callable[[], bool],
        emergency_stop: Callable[[], None],
        request_quit: Callable[[], None],
        open_advanced_diagnostics: Callable[[], None],
        window_closed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self._configuration = configuration
        self._preferences = initial_preferences
        self._request_toggle = request_toggle
        self._emergency_stop_callback = emergency_stop
        self._request_quit = request_quit
        self._open_advanced_diagnostics = open_advanced_diagnostics
        self._window_closed = window_closed
        self._close_handled = False
        self._shortcuts: list[QShortcut] = []

        self.setWindowTitle("DragonSword Accessibility")
        self.setMinimumSize(640, 480)

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(16)

        title = QLabel("DragonSword Accessibility")
        title.setObjectName("title")
        description = QLabel(
            "This is the accessibility settings application for DragonSword: "
            "Awakening."
        )
        description.setObjectName("subtitle")
        description.setWordWrap(True)
        self._readiness = QLabel(READINESS_MESSAGE)
        self._readiness.setObjectName("readiness")
        self._readiness.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(description)
        layout.addWidget(self._readiness)

        preferences_group = QGroupBox("Interface preferences")
        form = QFormLayout(preferences_group)
        self._text_size = QComboBox()
        self._text_size.setAccessibleName("Text size")
        for value, label in TEXT_SCALE_LABELS.items():
            self._text_size.addItem(label, value.value)
        text_label = QLabel("&Text size")
        text_label.setBuddy(self._text_size)
        form.addRow(text_label, self._text_size)

        self._color_scheme = QComboBox()
        self._color_scheme.setAccessibleName("Color scheme")
        for value, label in COLOR_SCHEME_LABELS.items():
            self._color_scheme.addItem(label, value.value)
        color_label = QLabel("&Color scheme")
        color_label.setBuddy(self._color_scheme)
        form.addRow(color_label, self._color_scheme)
        layout.addWidget(preferences_group)

        self._status = QLabel()
        self._status.setObjectName("settingsStatus")
        self._status.setWordWrap(True)
        self._status.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(self._status)

        self._apply_button = QPushButton("Apply settings")
        self._apply_button.setAccessibleName("Apply settings")
        self._apply_button.clicked.connect(self._apply_settings)
        layout.addWidget(self._apply_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self._advanced_button = QPushButton("Open Advanced Diagnostics")
        self._advanced_button.setAccessibleName("Open Advanced Diagnostics")
        self._advanced_button.clicked.connect(self._open_advanced)
        layout.addWidget(self._advanced_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self._stop_button = QPushButton("Emergency stop (F9)")
        self._stop_button.setAccessibleName("Emergency stop")
        self._stop_button.clicked.connect(self._emergency_stop)
        layout.addWidget(self._stop_button, alignment=Qt.AlignmentFlag.AlignLeft)

        shortcuts = QLabel(
            "F8 requests enable/disable but remains unavailable. "
            "F9 is emergency stop. F10 quits."
        )
        shortcuts.setObjectName("hotkeys")
        shortcuts.setWordWrap(True)
        layout.addWidget(shortcuts)
        layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scroll.setWidget(content)
        self.setCentralWidget(scroll)

        self.setTabOrder(self._text_size, self._color_scheme)
        self.setTabOrder(self._color_scheme, self._apply_button)
        self.setTabOrder(self._apply_button, self._advanced_button)
        self.setTabOrder(self._advanced_button, self._stop_button)
        self._install_shortcuts()
        self._select_preferences(initial_preferences)
        apply_interface_preferences(self, initial_preferences)
        self._text_size.setFocus()

    @property
    def preferences(self) -> InterfacePreferences:
        return self._preferences

    def show_configuration_status(self, status: ConfigurationStatus) -> None:
        messages = {
            ConfigurationStatus.DEFAULTS_MISSING: (
                "Default interface settings are in use."
            ),
            ConfigurationStatus.LOADED: "Saved interface settings loaded.",
            ConfigurationStatus.DEFAULTS_INVALID: (
                "Stored settings were refused. Safe defaults are in use."
            ),
            ConfigurationStatus.SAVED: "Settings applied and saved.",
            ConfigurationStatus.SAVE_FAILED_PRESERVED: (
                "Settings applied for this session, but could not be saved. "
                "Previous saved settings were preserved."
            ),
        }
        self._status.setText(messages[status])

    def deactivate_shortcuts(self) -> None:
        for shortcut in self._shortcuts:
            shortcut.setEnabled(False)

    def activate_shortcuts(self) -> None:
        for shortcut in self._shortcuts:
            shortcut.setEnabled(True)

    def show_advanced_diagnostics_failure(self) -> None:
        self._status.setText(
            "Advanced Diagnostics could not be opened. Settings remain available."
        )

    def _install_shortcuts(self) -> None:
        for key, callback in (
            ("F8", self._toggle),
            ("F9", self._emergency_stop),
            ("F10", self._request_quit),
        ):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
            shortcut.activated.connect(callback)
            self._shortcuts.append(shortcut)

    def _select_preferences(self, preferences: InterfacePreferences) -> None:
        self._text_size.setCurrentIndex(
            self._text_size.findData(preferences.text_scale.value)
        )
        self._color_scheme.setCurrentIndex(
            self._color_scheme.findData(preferences.color_scheme.value)
        )

    def _selected_preferences(self) -> InterfacePreferences:
        return InterfacePreferences(
            InterfaceTextScale(self._text_size.currentData()),
            InterfaceColorScheme(self._color_scheme.currentData()),
        )

    def _apply_settings(self) -> None:
        preferences = self._selected_preferences()
        self._preferences = preferences
        apply_interface_preferences(self, preferences)
        result = self._configuration.save(preferences)
        self.show_configuration_status(result.status)

    def _toggle(self) -> None:
        self._request_toggle()
        self._status.setText(
            "Enable/disable remains unavailable. Automation and game input are disabled."
        )

    def _emergency_stop(self) -> None:
        self._emergency_stop_callback()
        self._status.setText("Emergency stop applied. Automation is disabled.")

    def _open_advanced(self) -> None:
        self._open_advanced_diagnostics()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt API)
        if not self._close_handled and self._window_closed is not None:
            self._close_handled = True
            self._window_closed()
        event.accept()
