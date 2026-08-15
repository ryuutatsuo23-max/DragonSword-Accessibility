from __future__ import annotations

import json
import io
import os
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt
from PySide6.QtGui import QAccessible
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QPushButton,
    QScrollArea,
)

from dragonsword_accessibility.app import (
    ApplicationShell,
    main,
    parse_args,
    requests_diagnostic_interface,
)
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.models import (
    ArmedInactiveComboReason,
    ArmedInactiveComboResult,
    ArmedInactiveComboState,
    AudibleCueStatus,
    AutomationState,
    ComboCorrelationReason,
    ComboCorrelationResult,
    ComboCorrelationScope,
    ComboCorrelationStatus,
    ComboSampleStability,
    ConfigurationResult,
    ConfigurationStatus,
    ForegroundGateReason,
    ForegroundGateStatus,
    GlobalHotkeyReason,
    GlobalHotkeyRegistrationState,
    GlobalHotkeyResult,
    GlobalHotkeyTriggerState,
    InterfaceColorScheme,
    InterfacePreferences,
    InterfaceTextScale,
    MemoryStatus,
)
from dragonsword_accessibility.services.configuration import ConfigurationService
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.ui.main_window import MainWindow
from dragonsword_accessibility.ui.settings_window import (
    COLOR_SCHEME_LABELS,
    HIGH_CONTRAST_DARK_TOKENS,
    READINESS_MESSAGE,
    SettingsWindow,
    TEXT_SCALE_LABELS,
    interface_stylesheet,
)


def relative_luminance(color: str) -> float:
    channels = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
    linear = [
        value / 12.92
        if value <= 0.04045
        else ((value + 0.055) / 1.055) ** 2.4
        for value in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast_ratio(first: str, second: str) -> float:
    lighter, darker = sorted(
        (relative_luminance(first), relative_luminance(second)), reverse=True
    )
    return (lighter + 0.05) / (darker + 0.05)


class FakeConfiguration:
    def __init__(
        self,
        status: ConfigurationStatus = ConfigurationStatus.SAVED,
    ) -> None:
        self.status = status
        self.saved: list[InterfacePreferences] = []

    def save(self, preferences: InterfacePreferences) -> ConfigurationResult:
        self.saved.append(preferences)
        return ConfigurationResult(preferences, self.status)


class CountingEngine(CombatEngine):
    def __init__(self) -> None:
        super().__init__(BuildValidationMemoryService(), DisabledInputService())
        self.shutdown_requests = 0

    def shutdown(self) -> bool:
        self.shutdown_requests += 1
        return super().shutdown()


class SyntheticMemoryService:
    """Disconnected memory service exposing only injected sanitized state."""

    def __init__(self, status: MemoryStatus) -> None:
        self._status = status
        self._listeners = []
        self.closed = False

    def status(self) -> MemoryStatus:
        return self._status

    def close(self) -> bool:
        self.closed = True
        self._listeners.clear()
        return True

    def armed_ui_ready(self) -> None:
        pass

    def arm_inactive_combo(self) -> bool:
        return False

    def global_arm_inactive_combo(self) -> bool:
        return False

    def global_hotkey_registration_ready(self) -> bool:
        return False

    def refuse_global_hotkeys(self, *, error: bool) -> None:
        pass

    def cancel_armed_inactive_combo(self) -> bool:
        return False

    def add_armed_state_listener(self, listener) -> None:
        self._listeners.append(listener)

    def add_armed_terminal_listener(self, listener) -> None:
        pass


def ready_armed_result() -> ArmedInactiveComboResult:
    return ArmedInactiveComboResult(
        ArmedInactiveComboState.READY,
        ArmedInactiveComboReason.READY,
        2,
        ComboSampleStability.NOT_OBSERVED,
        None,
        None,
        None,
        ForegroundGateStatus.NOT_CHECKED,
        ForegroundGateReason.NOT_CHECKED,
        AudibleCueStatus.NOT_EMITTED,
    )


def synthetic_diagnostic_engine(state: str) -> CombatEngine:
    status = BuildValidationMemoryService().status()
    correlations = {
        "active_matched": ComboCorrelationResult(
            ComboCorrelationStatus.MATCHED,
            ComboCorrelationReason.STABLE_PAIR_IN_CATALOG,
            ComboCorrelationScope.ACTIVE_COMPONENT,
        ),
        "inactive_matched": ComboCorrelationResult(
            ComboCorrelationStatus.MATCHED,
            ComboCorrelationReason.STABLE_PAIR_IN_CATALOG,
            ComboCorrelationScope.SELECTED_INACTIVE,
        ),
        "refused": ComboCorrelationResult.refused(),
        "error": ComboCorrelationResult.error(),
    }
    if state in correlations:
        status = replace(status, combo_correlation=correlations[state])
    if state in {"armed_ready", "global_registered"}:
        status = replace(status, armed_inactive_combo=ready_armed_result())

    engine = CombatEngine(SyntheticMemoryService(status), DisabledInputService())
    if state == "global_registered":
        engine._global_hotkey_failure = GlobalHotkeyResult(
            GlobalHotkeyRegistrationState.REGISTERED,
            GlobalHotkeyReason.REGISTERED,
            GlobalHotkeyTriggerState.WAITING,
            GlobalHotkeyReason.WAITING,
        )
    return engine


class SettingsWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.configuration = FakeConfiguration()
        self.toggle_calls = 0
        self.stop_calls = 0
        self.quit_calls = 0
        self.open_calls = 0
        self.window = SettingsWindow(
            self.configuration,
            InterfacePreferences(),
            request_toggle=self._toggle,
            emergency_stop=self._stop,
            request_quit=self._quit,
            open_advanced_diagnostics=self._open,
        )

    def tearDown(self) -> None:
        self.window.close()
        self.application.processEvents()

    def _toggle(self) -> bool:
        self.toggle_calls += 1
        return False

    def _stop(self) -> None:
        self.stop_calls += 1

    def _quit(self) -> None:
        self.quit_calls += 1

    def _open(self) -> None:
        self.open_calls += 1

    def test_exact_normal_content_and_no_gameplay_placeholders(self) -> None:
        labels = [label.text() for label in self.window.findChildren(QLabel)]
        buttons = [button.text() for button in self.window.findChildren(QPushButton)]
        self.assertEqual(self.window.windowTitle(), "DragonSword Accessibility")
        self.assertIn("DragonSword Accessibility", labels)
        self.assertIn(READINESS_MESSAGE, labels)
        self.assertEqual(
            buttons,
            [
                "Apply settings",
                "Open Advanced Diagnostics",
                "Emergency stop (F9)",
            ],
        )
        visible_text = " ".join(labels + buttons).lower()
        for forbidden in (
            "detection",
            "announcement",
            "hero",
            "team",
            "awakening setting",
            "master skill",
            "screen capture",
            "combat setting",
        ):
            self.assertNotIn(forbidden, visible_text)

    def test_exact_options_and_safe_defaults_are_typed(self) -> None:
        self.assertEqual(
            [self.window._text_size.itemText(index) for index in range(3)],
            list(TEXT_SCALE_LABELS.values()),
        )
        self.assertEqual(
            [self.window._color_scheme.itemText(index) for index in range(2)],
            list(COLOR_SCHEME_LABELS.values()),
        )
        self.assertEqual(
            InterfaceTextScale(self.window._text_size.currentData()),
            InterfaceTextScale.DEFAULT,
        )
        self.assertEqual(
            InterfaceColorScheme(self.window._color_scheme.currentData()),
            InterfaceColorScheme.SYSTEM,
        )

    def test_apply_success_failure_and_scaling_do_not_compound(self) -> None:
        self.window._text_size.setCurrentIndex(1)
        self.window._color_scheme.setCurrentIndex(1)
        self.window._apply_button.click()
        first_style = self.window.styleSheet()
        self.window._apply_button.click()
        self.assertEqual(self.window.styleSheet(), first_style)
        self.assertIn("18px", first_style)
        self.assertEqual(
            self.configuration.saved[-1],
            InterfacePreferences(
                InterfaceTextScale.LARGE,
                InterfaceColorScheme.HIGH_CONTRAST_DARK,
            ),
        )
        self.assertEqual(self.window._status.text(), "Settings applied and saved.")

        self.window._text_size.setCurrentIndex(0)
        self.window._color_scheme.setCurrentIndex(0)
        self.window._apply_button.click()
        self.assertIn("14px", self.window.styleSheet())
        self.assertNotIn(HIGH_CONTRAST_DARK_TOKENS["background"], self.window.styleSheet())

        self.configuration.status = ConfigurationStatus.SAVE_FAILED_PRESERVED
        self.window._apply_button.click()
        self.assertEqual(
            self.window._status.text(),
            "Settings applied for this session, but could not be saved. "
            "Previous saved settings were preserved.",
        )

    def test_both_schemes_and_fixed_high_contrast_tokens_are_deterministic(self) -> None:
        system = interface_stylesheet(InterfacePreferences())
        dark_preferences = InterfacePreferences(
            InterfaceTextScale.DEFAULT,
            InterfaceColorScheme.HIGH_CONTRAST_DARK,
        )
        dark = interface_stylesheet(dark_preferences)
        self.assertEqual(dark, interface_stylesheet(dark_preferences))
        self.assertNotIn(HIGH_CONTRAST_DARK_TOKENS["background"], system)
        for token in HIGH_CONTRAST_DARK_TOKENS.values():
            self.assertIn(token, dark)
        self.assertIn("QComboBox:focus, QPushButton:focus", dark)
        self.assertIn("selection-background-color", dark)
        self.assertIn("QComboBox:disabled, QPushButton:disabled", dark)

    def test_custom_palette_meets_documented_text_and_non_text_contrast(self) -> None:
        token = HIGH_CONTRAST_DARK_TOKENS
        text_pairs = {
            "normal text on background": ("text", "background"),
            "normal text on surface": ("text", "surface"),
            "control text": ("text", "control"),
            "muted text": ("muted_text", "background"),
            "disabled text": ("disabled_text", "disabled_background"),
            "selection text": ("selection_text", "selection"),
        }
        for name, (foreground, background) in text_pairs.items():
            with self.subTest(name=name):
                self.assertGreaterEqual(
                    contrast_ratio(token[foreground], token[background]), 4.5
                )

        non_text_pairs = {
            "control border": ("control_border", "control"),
            "button and combo focus": ("focus", "control"),
            "readiness emphasis": ("readiness_border", "surface"),
        }
        for name, (foreground, background) in non_text_pairs.items():
            with self.subTest(name=name):
                self.assertGreaterEqual(
                    contrast_ratio(token[foreground], token[background]), 3.0
                )

    def test_labels_buddies_accessible_names_and_static_focus_policy(self) -> None:
        buddy_map = {
            label.text().replace("&", ""): label.buddy()
            for label in self.window.findChildren(QLabel)
            if label.buddy() is not None
        }
        self.assertIs(buddy_map["Text size"], self.window._text_size)
        self.assertIs(buddy_map["Color scheme"], self.window._color_scheme)
        self.assertEqual(self.window._text_size.accessibleName(), "Text size")
        self.assertEqual(self.window._color_scheme.accessibleName(), "Color scheme")
        self.assertEqual(self.window._apply_button.accessibleName(), "Apply settings")
        self.assertEqual(
            self.window._advanced_button.accessibleName(),
            "Open Advanced Diagnostics",
        )
        self.assertEqual(self.window._stop_button.accessibleName(), "Emergency stop")
        for label in self.window.findChildren(QLabel):
            self.assertEqual(label.focusPolicy(), Qt.FocusPolicy.NoFocus)

    def test_exact_tab_order_and_initial_focus_is_actionable(self) -> None:
        self.window.show()
        self.application.processEvents()
        self.assertIs(self.application.focusWidget(), self.window._text_size)
        expected = (
            self.window._color_scheme,
            self.window._apply_button,
            self.window._advanced_button,
            self.window._stop_button,
        )
        for widget in expected:
            QTest.keyClick(self.window, Qt.Key.Key_Tab)
            self.application.processEvents()
            self.assertIs(self.application.focusWidget(), widget)
        self.assertNotIsInstance(self.application.focusWidget(), QLabel)

        reverse = (
            self.window._advanced_button,
            self.window._apply_button,
            self.window._color_scheme,
            self.window._text_size,
        )
        for widget in reverse:
            QTest.keyClick(
                self.window,
                Qt.Key.Key_Tab,
                Qt.KeyboardModifier.ShiftModifier,
            )
            self.application.processEvents()
            self.assertIs(self.application.focusWidget(), widget)

    def test_1280_by_720_remains_usable_at_extra_large_scale(self) -> None:
        self.window.resize(1280, 720)
        self.window._text_size.setCurrentIndex(2)
        self.window._apply_button.click()
        self.window.show()
        self.application.processEvents()
        scroll = self.window.centralWidget()
        for control in (
            self.window._text_size,
            self.window._color_scheme,
            self.window._apply_button,
            self.window._advanced_button,
            self.window._stop_button,
        ):
            scroll.ensureWidgetVisible(control)
            self.application.processEvents()
            self.assertTrue(control.isVisible())

    def test_shortcuts_remain_safe_and_open_is_explicit(self) -> None:
        self.window.show()
        self.application.processEvents()
        QTest.keyClick(self.window, Qt.Key.Key_F8)
        QTest.keyClick(self.window, Qt.Key.Key_F9)
        QTest.keyClick(self.window, Qt.Key.Key_F10)
        self.application.processEvents()
        self.assertEqual(self.toggle_calls, 1)
        self.assertEqual(self.stop_calls, 1)
        self.assertEqual(self.quit_calls, 1)
        self.assertEqual(self.open_calls, 0)
        self.window._advanced_button.click()
        self.assertEqual(self.open_calls, 1)
        self.assertTrue(all(shortcut.isEnabled() for shortcut in self.window._shortcuts))

    def test_repeated_apply_adds_no_controls_or_accessibility_announcements(self) -> None:
        before = (
            len(self.window.findChildren(QComboBox)),
            len(self.window.findChildren(QPushButton)),
        )
        self.window._apply_button.click()
        self.window._apply_button.click()
        after = (
            len(self.window.findChildren(QComboBox)),
            len(self.window.findChildren(QPushButton)),
        )
        self.assertEqual(before, after)
        source = Path(__file__).parents[1] / "src" / "dragonsword_accessibility" / "ui" / "settings_window.py"
        text = source.read_text(encoding="utf-8")
        self.assertNotIn("QAccessible", text)
        self.assertNotIn("announcement", text.lower())

    def test_status_text_never_includes_private_configuration_fields(self) -> None:
        for status in ConfigurationStatus:
            self.window.show_configuration_status(status)
            public = self.window._status.text().lower()
            for forbidden in (
                "path",
                "digest",
                "profile",
                "exception",
                "native error",
                "party slot",
                "account",
            ):
                self.assertNotIn(forbidden, public)


class AdvancedDiagnosticsResponsiveTests(unittest.TestCase):
    FORM_LABELS = (
        "Input mode",
        "Automation",
        "Memory service",
        "Build validation",
        "Validation detail",
        "Read path verification",
        "Active party slot",
        "Target lock",
        "Active combo component",
        "Combo signal candidates",
        "Inactive-slot candidate observation",
        "Categorical combo correlation",
        "Armed inactive-slot observation",
        "Global observation hotkeys",
        "Authoritative state",
        "Input service",
        "Allowed inputs",
        "Hotkey scope",
    )
    PREFERENCES = tuple(
        InterfacePreferences(scale, scheme)
        for scale in InterfaceTextScale
        for scheme in InterfaceColorScheme
    )
    PUBLIC_STATES = (
        "disconnected",
        "active_matched",
        "inactive_matched",
        "refused",
        "error",
        "armed_ready",
        "global_registered",
    )
    SUPPORTED_BOUNDARIES = (
        ("default-system", PREFERENCES[0], (720, 520)),
        ("default-dark", PREFERENCES[1], (720, 520)),
        ("large-system", PREFERENCES[2], (800, 600)),
        ("large-dark", PREFERENCES[3], (800, 600)),
        ("extra-large-system", PREFERENCES[4], (1024, 720)),
        ("extra-large-dark", PREFERENCES[5], (1024, 720)),
    )

    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.windows: list[MainWindow | SettingsWindow] = []

    def tearDown(self) -> None:
        for window in reversed(tuple(self.windows)):
            self._dispose(window)

    def _dispose(self, window: MainWindow | SettingsWindow) -> None:
        engine = window._engine if isinstance(window, MainWindow) else None
        window.close()
        self.application.processEvents()
        if engine is not None:
            self.assertTrue(engine._shutdown)
            self.assertTrue(engine._memory_service.closed)
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.application.processEvents()
        if window in self.windows:
            self.windows.remove(window)

    def _settle_layout(self, window: MainWindow) -> QScrollArea:
        scroll = window.centralWidget()
        self.assertIsInstance(scroll, QScrollArea)
        previous = None
        stable_passes = 0
        for _ in range(12):
            window.ensurePolished()
            root_layout = scroll.widget().layout()
            if root_layout is not None:
                root_layout.activate()
            self._form(window).activate()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
            self.application.processEvents()
            signature = (
                window.size(),
                scroll.viewport().size(),
                scroll.widget().size(),
                scroll.horizontalScrollBar().minimum(),
                scroll.horizontalScrollBar().maximum(),
                scroll.horizontalScrollBar().pageStep(),
                scroll.verticalScrollBar().minimum(),
                scroll.verticalScrollBar().maximum(),
                scroll.verticalScrollBar().pageStep(),
            )
            if signature == previous:
                stable_passes += 1
                if stable_passes == 2:
                    return scroll
            else:
                stable_passes = 0
                previous = signature
        self.fail("Qt layout geometry did not stabilize after posted layout events")

    def _window(
        self,
        preferences: InterfacePreferences = InterfacePreferences(),
        state: str = "disconnected",
    ) -> MainWindow:
        window = MainWindow(synthetic_diagnostic_engine(state), preferences)
        self.windows.append(window)
        return window

    def _show(
        self,
        preferences: InterfacePreferences,
        size: tuple[int, int],
        state: str,
    ) -> MainWindow:
        window = self._window(preferences, state)
        window.resize(*size)
        window.show()
        self._settle_layout(window)
        return window

    def _form(self, window: MainWindow) -> QFormLayout:
        form = window.findChild(QFormLayout)
        self.assertIsInstance(form, QFormLayout)
        assert form is not None
        return form

    def _form_pairs(self, window: MainWindow):
        form = self._form(window)
        pairs = []
        for row in range(form.rowCount()):
            label_item = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
            field_item = form.itemAt(row, QFormLayout.ItemRole.FieldRole)
            self.assertIsNotNone(label_item)
            self.assertIsNotNone(field_item)
            pairs.append((label_item.widget(), field_item.widget()))
        return pairs

    def _assert_actionable_controls_reachable(self, window: MainWindow) -> None:
        scroll = window.centralWidget()
        self.assertIsInstance(scroll, QScrollArea)
        viewport = scroll.viewport()
        controls = [
            button
            for button in window.findChildren(QPushButton)
            if button.isVisible() and button.isEnabled()
        ]
        self.assertTrue(controls)
        for control in controls:
            scroll.ensureWidgetVisible(control, 0, 0)
            self._settle_layout(window)
            control_rect = QRect(control.mapTo(viewport, QPoint(0, 0)), control.size())
            self.assertTrue(
                viewport.rect().intersects(control_rect),
                f"{control.accessibleName()} was not reachable through scrolling",
            )

    def test_exact_responsive_layout_properties(self) -> None:
        window = self._window()
        form = self._form(window)
        title = window.findChild(QLabel, "title")
        self.assertEqual(
            form.rowWrapPolicy(), QFormLayout.RowWrapPolicy.WrapAllRows
        )
        self.assertEqual(
            form.fieldGrowthPolicy(),
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow,
        )
        self.assertTrue(title.wordWrap())
        self.assertTrue(window._build_value.wordWrap())
        self.assertTrue(window._hotkey_value.wordWrap())
        self.assertEqual(window.minimumSize().width(), 720)
        self.assertEqual(window.minimumSize().height(), 520)
        self.assertEqual((window.width(), window.height()), (720, 520))

    def test_supported_preference_size_and_public_state_matrix(self) -> None:
        cases = [
            (f"{name}-{state}", preferences, size, state)
            for name, preferences, size in self.SUPPORTED_BOUNDARIES
            for state in self.PUBLIC_STATES
        ]
        cases.extend(
            (
                f"1280-{preferences.text_scale.value}-{preferences.color_scheme.value}",
                preferences,
                (1280, 720),
                state,
            )
            for preferences in self.PREFERENCES
            for state in self.PUBLIC_STATES
        )
        for name, preferences, size, state in cases:
            with self.subTest(name=name, state=state):
                window = self._show(preferences, size, state)
                scroll = window.centralWidget()
                self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
                self.assertGreater(scroll.verticalScrollBar().maximum(), 0)

                visible_widgets = [
                    *[label for label in window.findChildren(QLabel) if label.isVisible()],
                    *[
                        button
                        for button in window.findChildren(QPushButton)
                        if button.isVisible()
                    ],
                ]
                self.assertTrue(visible_widgets)
                for widget in visible_widgets:
                    self.assertGreater(widget.width(), 0)
                    self.assertGreater(widget.height(), 0)

                for label, _field in self._form_pairs(window):
                    self.assertGreaterEqual(label.width(), label.sizeHint().width())
                    self.assertGreaterEqual(label.height(), label.sizeHint().height())

                self._assert_actionable_controls_reachable(window)
                self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
                self._dispose(window)

    def test_stress_sizes_preserve_scrollable_actionable_content(self) -> None:
        stress_cases = (
            (InterfaceTextScale.LARGE, (720, 520)),
            (InterfaceTextScale.EXTRA_LARGE, (720, 520)),
            (InterfaceTextScale.EXTRA_LARGE, (800, 600)),
        )
        for scale, size in stress_cases:
            for scheme in InterfaceColorScheme:
                with self.subTest(scale=scale.value, scheme=scheme.value, size=size):
                    window = self._show(
                        InterfacePreferences(scale, scheme), size, "armed_ready"
                    )
                    scroll = window.centralWidget()
                    self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
                    self.assertGreaterEqual(scroll.horizontalScrollBar().maximum(), 0)
                    self._assert_actionable_controls_reachable(window)
                    self._dispose(window)

    def test_form_accessibility_relations_and_logical_order_are_preserved(self) -> None:
        window = self._show(InterfacePreferences(), (720, 520), "disconnected")
        pairs = self._form_pairs(window)
        self.assertEqual(tuple(label.text() for label, _field in pairs), self.FORM_LABELS)
        self.assertEqual(len(pairs), 18)

        for label, field in pairs:
            self.assertIs(label.buddy(), field)
            label_interface = QAccessible.queryAccessibleInterface(label)
            field_interface = QAccessible.queryAccessibleInterface(field)
            self.assertEqual(
                field_interface.role(), QAccessible.Role.StaticText
            )
            self.assertEqual(
                field_interface.text(QAccessible.Text.Name), field.text()
            )
            self.assertTrue(
                any(
                    target.object() is field
                    and relation is QAccessible.RelationFlag.Labelled
                    for target, relation in label_interface.relations()
                )
            )
            self.assertTrue(
                any(
                    target.object() is label
                    and relation is QAccessible.RelationFlag.Label
                    for target, relation in field_interface.relations()
                )
            )

        status_group = window.findChild(QGroupBox)
        self.assertIsNotNone(status_group)
        group_interface = QAccessible.queryAccessibleInterface(status_group)
        accessible_row_order = tuple(
            group_interface.child(index).object()
            for index in range(group_interface.childCount())
        )
        self.assertEqual(
            accessible_row_order,
            tuple(widget for pair in pairs for widget in pair),
        )

        scroll = window.centralWidget()
        for label in window.findChildren(QLabel):
            self.assertEqual(label.focusPolicy(), Qt.FocusPolicy.NoFocus)
        self.assertEqual(scroll.focusPolicy(), Qt.FocusPolicy.NoFocus)
        self.assertEqual(
            scroll.horizontalScrollBar().focusPolicy(), Qt.FocusPolicy.NoFocus
        )
        self.assertEqual(
            scroll.verticalScrollBar().focusPolicy(), Qt.FocusPolicy.NoFocus
        )

    def _assert_tab_cycle(self, state: str, names: tuple[str, ...]) -> None:
        window = self._show(InterfacePreferences(), (720, 520), state)
        buttons = {
            button.accessibleName(): button
            for button in window.findChildren(QPushButton)
        }
        first = buttons[names[0]]
        first.setFocus()
        self.application.processEvents()
        self.assertIs(self.application.focusWidget(), first)
        for name in (*names[1:], names[0]):
            QTest.keyClick(window, Qt.Key.Key_Tab)
            self.application.processEvents()
            self.assertIs(self.application.focusWidget(), buttons[name])
        self._dispose(window)

    def test_tab_order_for_disconnected_armed_and_registered_states(self) -> None:
        cases = (
            ("disconnected", ("Emergency stop",)),
            (
                "armed_ready",
                (
                    "Arm one inactive-slot observation",
                    "Cancel armed observation",
                    "Emergency stop",
                ),
            ),
            (
                "global_registered",
                ("Cancel armed observation", "Emergency stop"),
            ),
        )
        for state, names in cases:
            with self.subTest(state=state):
                self._assert_tab_cycle(state, names)

    def test_shortcuts_and_no_accessibility_announcement_path_are_preserved(self) -> None:
        window = self._show(InterfacePreferences(), (720, 520), "disconnected")
        QTest.keyClick(window, Qt.Key.Key_F8)
        self.application.processEvents()
        self.assertIs(window._engine.snapshot().automation, AutomationState.UNAVAILABLE)
        self.assertTrue(window._engine.snapshot().last_event.startswith("F8 refused"))

        QTest.keyClick(window, Qt.Key.Key_F9)
        self.application.processEvents()
        self.assertIs(window._engine.snapshot().automation, AutomationState.DISABLED)
        self.assertTrue(window._engine.snapshot().last_event.startswith("F9 emergency stop"))

        source = (
            Path(__file__).parents[1]
            / "src"
            / "dragonsword_accessibility"
            / "ui"
            / "main_window.py"
        ).read_text(encoding="utf-8")
        for forbidden in (
            "QAccessibleEvent",
            "updateAccessibility",
            "announcement",
            "speech",
        ):
            self.assertNotIn(forbidden.lower(), source.lower())

        QTest.keyClick(window, Qt.Key.Key_F10)
        self.application.processEvents()
        self.assertFalse(window.isVisible())
        self.assertTrue(window._engine._shutdown)

    def test_offscreen_settings_to_advanced_transition_uses_injected_preferences(self) -> None:
        engine = synthetic_diagnostic_engine("disconnected")
        diagnostic = None

        def open_diagnostics() -> None:
            nonlocal diagnostic
            settings.hide()
            diagnostic = MainWindow(engine, settings.preferences)
            self.windows.append(diagnostic)
            diagnostic.resize(1024, 720)
            diagnostic.show()

        settings = SettingsWindow(
            FakeConfiguration(),
            InterfacePreferences(),
            request_toggle=engine.request_automation_toggle,
            emergency_stop=engine.emergency_stop,
            request_quit=lambda: None,
            open_advanced_diagnostics=open_diagnostics,
        )
        self.windows.append(settings)
        settings._text_size.setCurrentIndex(2)
        settings._color_scheme.setCurrentIndex(1)
        settings._apply_button.click()
        settings.show()
        settings._advanced_button.click()
        self.application.processEvents()

        self.assertFalse(settings.isVisible())
        self.assertIsNotNone(diagnostic)
        assert diagnostic is not None
        self.assertIn("21px", diagnostic.styleSheet())
        self.assertEqual(
            diagnostic.centralWidget().horizontalScrollBar().maximum(), 0
        )


def disconnected_diagnostic_args() -> object:
    args = parse_args([])
    args.observation_profile = Path("disconnected-diagnostic")
    return args


class StartupLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.configuration_root = Path(self.temporary.name) / "isolated-config"
        self.configuration = ConfigurationService(self.configuration_root)

    def tearDown(self) -> None:
        self.temporary.cleanup()
        self.application.processEvents()

    def test_plain_and_smoke_startup_select_settings(self) -> None:
        self.assertFalse(requests_diagnostic_interface(parse_args([])))
        self.assertFalse(requests_diagnostic_interface(parse_args(["--smoke-test"])))
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            parse_args([]),
            configuration=self.configuration,
            engine=engine,
        )
        self.assertIsInstance(shell.active_window, SettingsWindow)
        self.assertIs(shell.engine, engine)
        shell.shutdown()

    def test_plain_startup_constructs_only_disconnected_disabled_services(self) -> None:
        with (
            patch(
                "dragonsword_accessibility.app.create_windows_backends",
                side_effect=AssertionError("process discovery attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.WindowsForegroundIdentityService",
                side_effect=AssertionError("foreground service attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.WindowsGlobalHotkeyRegistrar",
                side_effect=AssertionError("global hotkey attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.ValidatedProcessMemoryReader",
                side_effect=AssertionError("memory reader attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.validate_build",
                side_effect=AssertionError("executable inspection attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.QtSingleShotTimer",
                side_effect=AssertionError("timer dependency attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.WindowsAudibleCueService",
                side_effect=AssertionError("cue dependency attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.GlobalObservationHotkeyController",
                side_effect=AssertionError("hotkey controller attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.WindowsObservationLeaseBackend",
                side_effect=AssertionError("lease backend attempted"),
            ),
            patch(
                "dragonsword_accessibility.app.ObservationLeaseCoordinator",
                side_effect=AssertionError("lease coordinator attempted"),
            ),
        ):
            shell = ApplicationShell(
                self.application,
                parse_args([]),
                configuration=self.configuration,
                lease_backend_factory=lambda: (_ for _ in ()).throw(
                    AssertionError("lease backend attempted")
                ),
                lease_coordinator_factory=lambda **_kwargs: (_ for _ in ()).throw(
                    AssertionError("lease coordinator attempted")
                ),
            )
        snapshot = shell.engine.snapshot()
        self.assertFalse(snapshot.memory.connected)
        self.assertFalse(snapshot.input_available)
        self.assertEqual(snapshot.allowed_inputs, ())
        self.assertEqual(
            snapshot.last_event, "Application initialized; no game access attempted."
        )
        self.assertFalse(self.configuration_root.exists())
        shell.shutdown()

    def test_plain_smoke_main_injects_temporary_configuration(self) -> None:
        fake_application = unittest.mock.Mock()
        fake_application.exec.return_value = 0
        fake_shell = unittest.mock.Mock()
        with (
            patch(
                "dragonsword_accessibility.app.QApplication",
                return_value=fake_application,
            ),
            patch(
                "dragonsword_accessibility.app.ApplicationShell",
                return_value=fake_shell,
            ) as shell_type,
            patch("dragonsword_accessibility.app.QTimer.singleShot"),
        ):
            self.assertEqual(main(["--smoke-test"]), 0)

        configuration = shell_type.call_args.kwargs["configuration"]
        self.assertIsInstance(configuration, ConfigurationService)
        self.assertIsNotNone(configuration._configuration_directory)
        self.assertFalse(configuration._configuration_directory.exists())
        fake_shell.shutdown.assert_called_once_with()

    def test_every_existing_explicit_diagnostic_mode_selects_diagnostics(self) -> None:
        build = ["--build-profile", "build.json"]
        active = build + [
            "--verify-read-path",
            "--observation-profile", "active.json",
        ]
        combo = active + ["--combo-verifier-profile", "combo.json"]
        signal = combo + ["--combo-signal-candidate-profile", "signal.json"]
        commands = (
            build,
            build + ["--verify-read-path"],
            active + ["--observe-active-slot"],
            active + [
                "--target-observation-profile", "target.json",
                "--observe-target-lock",
            ],
            combo + ["--verify-active-combo-component"],
            signal + ["--observe-combo-signal-candidates"],
            signal + [
                "--observe-inactive-combo-signal-candidates",
                "--inactive-party-slot", "2",
            ],
            signal + [
                "--arm-inactive-combo-signal-candidates",
                "--inactive-party-slot", "2",
            ],
            signal + [
                "--arm-inactive-combo-signal-candidates",
                "--inactive-party-slot", "2",
                "--global-observation-hotkey",
            ],
            signal + [
                "--observe-combo-signal-candidates",
                "--combo-correlation-profile", "catalog.json",
                "--match-combo-correlation",
            ],
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(requests_diagnostic_interface(parse_args(command)))

    def test_explicit_diagnostic_startup_loads_preferences_safely(self) -> None:
        root = self.configuration_root
        root.mkdir(parents=True)
        (root / "settings.json").write_text(json.dumps({
            "schema_version": 1,
            "ui": {
                "text_scale_percent": 125,
                "color_scheme": "high_contrast_dark",
            },
        }), encoding="utf-8")
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            disconnected_diagnostic_args(),
            configuration=self.configuration,
            engine=engine,
        )
        self.assertIsInstance(shell.active_window, MainWindow)
        self.assertIn("18px", shell.active_window.styleSheet())
        self.assertIn(
            HIGH_CONTRAST_DARK_TOKENS["background"],
            shell.active_window.styleSheet(),
        )
        shell.shutdown()

    def test_open_advanced_hides_settings_reuses_engine_and_owns_shortcuts_once(self) -> None:
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            parse_args([]),
            configuration=self.configuration,
            engine=engine,
        )
        shell.show()
        self.application.processEvents()
        settings = shell.settings_window
        assert settings is not None
        settings._text_size.setCurrentIndex(2)
        settings._color_scheme.setCurrentIndex(1)
        settings._apply_button.click()
        original_show = MainWindow.show

        def checked_show(window: MainWindow) -> None:
            self.assertFalse(settings.isVisible())
            self.assertTrue(
                all(not shortcut.isEnabled() for shortcut in settings._shortcuts)
            )
            original_show(window)

        with patch.object(MainWindow, "show", new=checked_show):
            settings._advanced_button.click()
        self.application.processEvents()
        self.assertFalse(settings.isVisible())
        self.assertIsInstance(shell.active_window, MainWindow)
        self.assertIs(shell.active_window._engine, engine)
        self.assertIn("21px", shell.active_window.styleSheet())
        self.assertTrue(all(not shortcut.isEnabled() for shortcut in settings._shortcuts))
        shell.active_window.resize(1280, 720)
        self.application.processEvents()
        scroll = shell.active_window.centralWidget()
        self.assertIsInstance(scroll, QScrollArea)
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        shell.active_window.close()
        self.application.processEvents()
        self.assertEqual(engine.shutdown_requests, 1)
        shell.shutdown()
        self.assertEqual(engine.shutdown_requests, 1)

    def test_failed_advanced_construction_recovers_settings_categorically(self) -> None:
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            parse_args([]),
            configuration=self.configuration,
            engine=engine,
        )
        shell.show()
        self.application.processEvents()
        settings = shell.settings_window
        assert settings is not None

        with patch.object(
            shell,
            "_new_diagnostic_window",
            side_effect=RuntimeError("private construction detail"),
        ):
            settings._advanced_button.click()

        self.assertIsNone(shell.diagnostic_window)
        self.assertTrue(settings.isVisible())
        self.assertTrue(all(shortcut.isEnabled() for shortcut in settings._shortcuts))
        self.assertEqual(
            settings._status.text(),
            "Advanced Diagnostics could not be opened. Settings remain available.",
        )
        self.assertNotIn("private", settings._status.text().lower())
        self.assertEqual(engine.shutdown_requests, 0)
        settings.close()
        self.application.processEvents()
        self.assertEqual(engine.shutdown_requests, 1)

    def test_failed_advanced_show_closes_replacement_and_recovers_settings(self) -> None:
        class FailingDiagnostic:
            def __init__(self) -> None:
                self.close_calls = 0
                self.delete_calls = 0

            def show(self) -> None:
                raise RuntimeError("private show detail")

            def close(self) -> None:
                self.close_calls += 1

            def deleteLater(self) -> None:
                self.delete_calls += 1

        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            parse_args([]),
            configuration=self.configuration,
            engine=engine,
        )
        shell.show()
        self.application.processEvents()
        settings = shell.settings_window
        assert settings is not None
        replacement = FailingDiagnostic()

        with patch.object(
            shell, "_new_diagnostic_window", return_value=replacement
        ):
            shell.open_advanced_diagnostics()

        self.assertIsNone(shell.diagnostic_window)
        self.assertTrue(settings.isVisible())
        self.assertTrue(all(shortcut.isEnabled() for shortcut in settings._shortcuts))
        self.assertEqual(replacement.close_calls, 1)
        self.assertEqual(replacement.delete_calls, 1)
        settings.close()
        self.application.processEvents()
        self.assertEqual(engine.shutdown_requests, 1)

    def test_repeated_advanced_request_constructs_only_one_window(self) -> None:
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            parse_args([]),
            configuration=self.configuration,
            engine=engine,
        )
        shell.show()
        self.application.processEvents()
        settings = shell.settings_window
        assert settings is not None

        with patch.object(
            shell,
            "_new_diagnostic_window",
            wraps=shell._new_diagnostic_window,
        ) as constructor:
            settings._advanced_button.click()
            shell.open_advanced_diagnostics()

        self.assertEqual(constructor.call_count, 1)
        self.assertIsInstance(shell.diagnostic_window, MainWindow)
        shell.close()
        self.application.processEvents()
        self.assertEqual(engine.shutdown_requests, 1)

    def test_settings_close_and_about_to_quit_shutdown_once(self) -> None:
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            parse_args([]),
            configuration=self.configuration,
            engine=engine,
        )
        shell.show()
        self.application.processEvents()
        shell.close()
        self.application.processEvents()
        self.application.aboutToQuit.emit()
        shell.shutdown()
        self.assertEqual(engine.shutdown_requests, 1)

    def test_settings_f10_requests_quit_and_shutdown_is_idempotent(self) -> None:
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            parse_args([]),
            configuration=self.configuration,
            engine=engine,
        )
        shell.show()
        self.application.processEvents()
        settings = shell.settings_window
        assert settings is not None
        with patch.object(settings, "_request_quit") as request_quit:
            settings._shortcuts[-1].activated.disconnect()
            settings._shortcuts[-1].activated.connect(request_quit)
            QTest.keyClick(settings, Qt.Key.Key_F10)
            self.application.processEvents()
        request_quit.assert_called_once_with()
        self.application.aboutToQuit.emit()
        shell.shutdown()
        self.assertEqual(engine.shutdown_requests, 1)

    def test_advanced_f10_closes_window_and_shutdown_is_idempotent(self) -> None:
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            parse_args([]),
            configuration=self.configuration,
            engine=engine,
        )
        shell.show()
        self.application.processEvents()
        settings = shell.settings_window
        assert settings is not None
        settings._advanced_button.click()
        self.application.processEvents()
        diagnostic = shell.diagnostic_window
        assert diagnostic is not None
        QTest.keyClick(diagnostic, Qt.Key.Key_F10)
        self.application.processEvents()
        self.assertFalse(diagnostic.isVisible())
        self.application.aboutToQuit.emit()
        shell.shutdown()
        self.assertEqual(engine.shutdown_requests, 1)

    def test_direct_diagnostic_startup_close_uses_shell_ownership(self) -> None:
        engine = CountingEngine()
        shell = ApplicationShell(
            self.application,
            disconnected_diagnostic_args(),
            configuration=self.configuration,
            engine=engine,
        )
        shell.show()
        self.application.processEvents()
        self.assertIsInstance(shell.active_window, MainWindow)
        shell.close()
        self.application.processEvents()
        shell.shutdown()
        self.assertEqual(engine.shutdown_requests, 1)

    def test_initial_diagnostic_construction_failure_closes_engine_once(self) -> None:
        engine = CountingEngine()
        with (
            patch.object(
                ApplicationShell,
                "_new_diagnostic_window",
                side_effect=RuntimeError("private constructor detail"),
            ),
            self.assertRaises(RuntimeError),
        ):
            ApplicationShell(
                self.application,
                disconnected_diagnostic_args(),
                configuration=self.configuration,
                engine=engine,
            )
        self.assertEqual(engine.shutdown_requests, 1)

    def test_main_window_direct_and_shared_close_ownership_is_explicit(self) -> None:
        direct_engine = CountingEngine()
        direct = MainWindow(direct_engine)
        direct.show()
        self.application.processEvents()
        direct.close()
        self.application.processEvents()
        direct.show()
        direct.close()
        self.application.processEvents()
        self.assertEqual(direct_engine.shutdown_requests, 1)

        shared_engine = CountingEngine()
        with self.assertRaises(ValueError):
            MainWindow(shared_engine, shutdown_on_close=False)
        with self.assertRaises(ValueError):
            MainWindow(
                shared_engine,
                shutdown_callback=shared_engine.shutdown,
            )
        shared = MainWindow(
            shared_engine,
            shutdown_on_close=False,
            shutdown_callback=shared_engine.shutdown,
        )
        shared.show()
        self.application.processEvents()
        shared.close()
        self.application.processEvents()
        shared.show()
        shared.close()
        self.application.processEvents()
        self.assertEqual(shared_engine.shutdown_requests, 1)
        self.assertTrue(shared_engine._shutdown)

    def test_application_shell_shutdown_is_exactly_once(self) -> None:
        engine = CountingEngine()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            shell = ApplicationShell(
                self.application,
                parse_args([]),
                configuration=self.configuration,
                engine=engine,
            )
            shell.shutdown()
            shell.shutdown()
        self.assertEqual(engine.shutdown_requests, 1)
        self.assertEqual(stderr.getvalue(), "")

    def test_timing_shell_disconnects_only_its_retained_qt_connection(self) -> None:
        class TimingResources:
            def __init__(self) -> None:
                self.shutdown_calls = 0

            def shutdown(self) -> bool:
                self.shutdown_calls += 1
                return True

        resources = TimingResources()
        stderr = io.StringIO()
        args = parse_args(
            [
                "--measure-target-lock-timing-once",
                "--timing-target-state",
                "absent",
                "--build-profile",
                "build.json",
                "--verify-read-path",
                "--observation-profile",
                "active.json",
                "--target-observation-profile",
                "target.json",
            ]
        )
        with (
            patch(
                "dragonsword_accessibility.app._TargetLockTimingApplicationResources",
                return_value=resources,
            ),
            redirect_stderr(stderr),
        ):
            shell = ApplicationShell(self.application, args)
            self.assertTrue(shell.shutdown())
            self.assertTrue(shell.shutdown())
        self.assertEqual(resources.shutdown_calls, 1)
        self.assertEqual(stderr.getvalue(), "")

    def test_existing_cli_errors_remain_refused(self) -> None:
        invalid = (
            ["--verify-read-path"],
            ["--observe-active-slot"],
            ["--global-observation-hotkey"],
            ["--combo-correlation-profile", "catalog.json"],
        )
        for command in invalid:
            with (
                self.subTest(command=command),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                parse_args(command)


if __name__ == "__main__":
    unittest.main()
