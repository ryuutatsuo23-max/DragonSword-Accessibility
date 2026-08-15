"""Diagnostic-only main window."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QMetaObject, Qt, Slot
from PySide6.QtGui import QCloseEvent, QKeySequence, QShortcut, QShowEvent
from PySide6.QtWidgets import (
    QFormLayout,
    QFrame,
    QGroupBox,
    QLabel,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.models import (
    ActiveSlotObservationState,
    ArmedInactiveComboState,
    ComboCorrelationScope,
    ComboCorrelationStatus,
    ComboGeometryState,
    ComboSignalCandidateStatus,
    ComboVerifierReason,
    ComboVerifierStatus,
    GlobalHotkeyRegistrationState,
    GlobalHotkeyTriggerState,
    InactiveComboSignalCandidateStatus,
    InterfacePreferences,
    TargetLockFact,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
    TargetLockObservationState,
)
from dragonsword_accessibility.ui.settings_window import apply_interface_preferences


class MainWindow(QMainWindow):
    """Advanced Diagnostics view.

    Direct construction owns engine shutdown by default. ``ApplicationShell``
    opts out only while it owns the same shared engine and application exit.
    """

    def __init__(
        self,
        engine: CombatEngine,
        preferences: InterfacePreferences | None = None,
        *,
        shutdown_on_close: bool = True,
        shutdown_callback: Callable[[], None] | None = None,
        emergency_stop_callback: Callable[[], None] | None = None,
        target_lock_monitoring: bool = False,
        dry_run_basic_attack: bool = False,
        controlled_basic_attack_once: bool = False,
        basic_attack_assist: bool = False,
        quit_callback: Callable[[], None] | None = None,
    ) -> None:
        if not shutdown_on_close and shutdown_callback is None:
            raise ValueError(
                "A shared MainWindow requires an explicit shutdown callback."
            )
        if shutdown_on_close and shutdown_callback is not None:
            raise ValueError("MainWindow shutdown ownership must be unambiguous.")
        super().__init__()
        self._engine = engine
        self._preferences = preferences or InterfacePreferences()
        self._shutdown_on_close = shutdown_on_close
        self._shutdown_callback = shutdown_callback
        self._emergency_stop_callback = emergency_stop_callback
        self._target_lock_monitoring = target_lock_monitoring
        self._dry_run_basic_attack = dry_run_basic_attack
        self._controlled_basic_attack_once = controlled_basic_attack_once
        self._basic_attack_assist = basic_attack_assist
        self._basic_attack_mode = (
            dry_run_basic_attack or controlled_basic_attack_once or basic_attack_assist
        )
        self._quit_callback = quit_callback
        if sum(
            int(value)
            for value in (
                dry_run_basic_attack,
                controlled_basic_attack_once,
                basic_attack_assist,
            )
        ) > 1:
            raise ValueError("BASIC_ATTACK modes are mutually exclusive.")
        if self._basic_attack_mode and (
            not target_lock_monitoring or quit_callback is None
        ):
            raise ValueError("BASIC_ATTACK diagnostics require monitor and quit ownership.")
        self._close_handled = False
        self.setWindowTitle("DragonSword Accessibility — Advanced Diagnostics")
        self.setMinimumSize(720, 520)

        self._mode_value = QLabel()
        self._automation_value = QLabel()
        self._memory_value = QLabel()
        self._build_value = QLabel()
        self._build_value.setWordWrap(True)
        self._build_detail_value = QLabel()
        self._build_detail_value.setWordWrap(True)
        self._read_path_value = QLabel()
        self._read_path_value.setWordWrap(True)
        self._active_slot_value = QLabel()
        self._active_slot_value.setWordWrap(True)
        self._target_lock_value = QLabel()
        self._target_lock_value.setWordWrap(True)
        self._target_lock_monitor_status_value = QLabel("Starting")
        self._target_lock_monitor_status_value.setWordWrap(True)
        self._foreground_value = QLabel("Unavailable")
        self._target_lock_monitor_fact_value = QLabel("Unavailable")
        self._target_lock_monitor_fact_value.setWordWrap(True)
        self._dry_run_decision_value = QLabel("Startup dependencies unavailable")
        self._dry_run_decision_value.setWordWrap(True)
        self._dry_run_count_value = QLabel(
            "0 / 1" if controlled_basic_attack_once else "0 / 0"
        )
        self._dry_run_proposal_value = QLabel("Unavailable")
        self._session_bound_value = QLabel("Unavailable")
        self._assist_interval_value = QLabel("Unavailable")
        self._assist_action_ceiling_value = QLabel("Unavailable")
        self._assist_duration_ceiling_value = QLabel("Unavailable")
        self._assist_first_action_value = QLabel("Immediate on fresh target")
        self._assist_subsequent_cadence_value = QLabel("Completion-based")
        self._combo_component_value = QLabel()
        self._combo_component_value.setWordWrap(True)
        self._combo_signal_candidates_value = QLabel()
        self._combo_signal_candidates_value.setWordWrap(True)
        self._inactive_combo_signal_candidates_value = QLabel()
        self._inactive_combo_signal_candidates_value.setWordWrap(True)
        self._combo_correlation_value = QLabel()
        self._combo_correlation_value.setWordWrap(True)
        self._armed_inactive_combo_value = QLabel()
        self._armed_inactive_combo_value.setWordWrap(True)
        self._global_hotkey_value = QLabel()
        self._global_hotkey_value.setWordWrap(True)
        self._state_value = QLabel()
        self._input_value = QLabel()
        self._allowlist_value = QLabel()
        self._hotkey_value = QLabel()
        self._hotkey_value.setWordWrap(True)
        self._event_value = QLabel()
        self._event_value.setWordWrap(True)

        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(16)

        title = QLabel("DragonSword Accessibility")
        title.setObjectName("title")
        title.setWordWrap(True)
        subtitle = QLabel(
            (
                "Bounded recurring foreground-only BASIC_ATTACK assist"
                if self._basic_attack_assist
                else "Foreground-only validation with one allowlisted BASIC_ATTACK action"
                if self._controlled_basic_attack_once
                else "Milestones 3E-D / 3E-E one-shot diagnostics — "
                "no automation or input"
            )
        )
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(subtitle)
        self._dry_run_banner = QLabel(
            "BASIC_ATTACK ASSIST — FOREGROUND ONLY"
            if self._basic_attack_assist
            else "CONTROLLED INPUT — ONE BASIC_ATTACK MAXIMUM"
            if self._controlled_basic_attack_once
            else "DRY RUN — NO GAME INPUT"
        )
        self._dry_run_banner.setObjectName("title")
        self._dry_run_banner.setWordWrap(True)
        self._dry_run_banner.setVisible(self._basic_attack_mode)
        layout.addWidget(self._dry_run_banner)

        status_group = QGroupBox("Fail-closed status")
        status_form = QFormLayout(status_group)
        status_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        status_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )
        status_form.addRow("Input mode", self._mode_value)
        status_form.addRow("Automation", self._automation_value)
        if self._target_lock_monitoring:
            status_form.addRow(
                "Monitor", self._target_lock_monitor_status_value
            )
            status_form.addRow("Game foreground", self._foreground_value)
            status_form.addRow(
                "Target", self._target_lock_monitor_fact_value
            )
        if self._basic_attack_mode:
            status_form.addRow("Current refusal/decision reason", self._dry_run_decision_value)
            status_form.addRow(
                (
                    "Accepted actions"
                    if self._basic_attack_assist
                    else "BASIC_ATTACK actions"
                    if self._controlled_basic_attack_once
                    else "Would perform BASIC_ATTACK count"
                ),
                self._dry_run_count_value,
            )
            status_form.addRow("Current action", self._dry_run_proposal_value)
            if self._basic_attack_assist:
                status_form.addRow("Session bound", self._session_bound_value)
                status_form.addRow(
                    "BASIC_ATTACK interval", self._assist_interval_value
                )
                status_form.addRow(
                    "Action ceiling", self._assist_action_ceiling_value
                )
                status_form.addRow(
                    "Enabled-duration ceiling",
                    self._assist_duration_ceiling_value,
                )
                status_form.addRow(
                    "First action", self._assist_first_action_value
                )
                status_form.addRow(
                    "Subsequent cadence", self._assist_subsequent_cadence_value
                )
        if not self._basic_attack_assist:
            status_form.addRow("Memory service", self._memory_value)
            status_form.addRow("Build validation", self._build_value)
            status_form.addRow("Validation detail", self._build_detail_value)
            status_form.addRow("Read path verification", self._read_path_value)
            status_form.addRow("Active party slot", self._active_slot_value)
            status_form.addRow("Target lock", self._target_lock_value)
            status_form.addRow("Active combo component", self._combo_component_value)
            status_form.addRow(
                "Combo signal candidates", self._combo_signal_candidates_value
            )
            status_form.addRow(
                "Inactive-slot candidate observation",
                self._inactive_combo_signal_candidates_value,
            )
            status_form.addRow(
                "Categorical combo correlation",
                self._combo_correlation_value,
            )
            status_form.addRow(
                "Armed inactive-slot observation",
                self._armed_inactive_combo_value,
            )
        status_form.addRow(
            (
                "Global BASIC_ATTACK hotkeys"
                if self._basic_attack_mode
                else "Global observation hotkeys"
            ),
            self._global_hotkey_value,
        )
        status_form.addRow("Authoritative state", self._state_value)
        status_form.addRow("Input service", self._input_value)
        status_form.addRow("Allowed inputs", self._allowlist_value)
        status_form.addRow("Hotkey scope", self._hotkey_value)
        layout.addWidget(status_group)

        event_frame = QFrame()
        event_frame.setObjectName("eventFrame")
        event_layout = QVBoxLayout(event_frame)
        event_heading = QLabel("Latest safety event")
        event_heading.setObjectName("eventHeading")
        event_layout.addWidget(event_heading)
        event_layout.addWidget(self._event_value)
        layout.addWidget(event_frame)

        self._arm_button = QPushButton("Arm one observation")
        self._arm_button.setAccessibleName("Arm one inactive-slot observation")
        self._arm_button.clicked.connect(self._arm_inactive_combo)
        layout.addWidget(self._arm_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self._cancel_button = QPushButton("Cancel armed observation")
        self._cancel_button.setAccessibleName("Cancel armed observation")
        self._cancel_button.clicked.connect(self._cancel_armed_inactive_combo)
        layout.addWidget(self._cancel_button, alignment=Qt.AlignmentFlag.AlignLeft)

        self._global_instructions = QLabel(
            "In DragonSword, manually press E, then press global F7 while "
            "DragonSword remains foreground. F7 starts the existing two-second "
            "countdown. Listen for the cue and keep the banner visible at the cue "
            "and for at least one second afterward. Values remain uninterpreted."
        )
        self._global_instructions.setWordWrap(True)
        self._global_instructions.setObjectName("globalInstructions")
        layout.addWidget(self._global_instructions)

        stop_button = QPushButton("Emergency stop (F9)")
        stop_button.setAccessibleName("Emergency stop")
        stop_button.clicked.connect(self._emergency_stop)
        layout.addWidget(stop_button, alignment=Qt.AlignmentFlag.AlignLeft)

        hotkeys = QLabel(
            (
                (
                    "F8  Enable/disable assist     F9  Emergency stop     F10  Quit"
                    if self._basic_attack_assist
                    else "F8  Arm/disable one action     F9  Emergency stop     F10  Quit"
                    if self._controlled_basic_attack_once
                    else "F8  Enable/disable dry run     F9  Emergency stop     F10  Quit"
                )
                if self._basic_attack_mode
                else "F8  Request enable/disable (refused)     "
                "F9  Emergency stop     F10  Quit"
            )
        )
        hotkeys.setObjectName("hotkeys")
        hotkeys.setWordWrap(True)
        layout.addWidget(hotkeys)
        layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scroll.setWidget(root)
        self.setCentralWidget(scroll)
        self._ui_ready_queued = False
        self._armed_controls_ready = False
        self._engine.add_armed_state_listener(self.refresh)
        self._engine.add_global_hotkey_listener(self.refresh)
        self._engine.add_dry_run_state_listener(self.refresh)
        self._install_shortcuts()
        self._apply_style()
        self.refresh()

    def _install_shortcuts(self) -> None:
        if not self._basic_attack_assist:
            toggle = QShortcut(QKeySequence("F8"), self)
            toggle.setContext(Qt.ShortcutContext.ApplicationShortcut)
            toggle.activated.connect(self._toggle_requested)
        stop = QShortcut(QKeySequence("F9"), self)
        stop.setContext(Qt.ShortcutContext.ApplicationShortcut)
        stop.activated.connect(self._emergency_stop)
        quit_shortcut = QShortcut(QKeySequence("F10"), self)
        quit_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        quit_shortcut.activated.connect(self._quit_requested)

    def _quit_requested(self) -> None:
        if self._basic_attack_mode:
            self._engine.request_quit()
            assert self._quit_callback is not None
            self._quit_callback()
            self.refresh()
            return
        self.close()

    def _toggle_requested(self) -> None:
        self._engine.request_automation_toggle()
        self.refresh()

    def _emergency_stop(self) -> None:
        self._engine.emergency_stop()
        if self._emergency_stop_callback is not None:
            self._emergency_stop_callback()
        self.refresh()

    def _arm_inactive_combo(self) -> None:
        self._engine.arm_inactive_combo()
        self.refresh()

    def _cancel_armed_inactive_combo(self) -> None:
        self._engine.cancel_armed_inactive_combo()
        self.refresh()

    def show_target_lock_monitor_status(
        self,
        status: TargetLockMonitorStatus,
        fact: TargetLockFact | None,
    ) -> None:
        """Replace the current sanitized B2 monitor presentation in place."""

        if type(status) is not TargetLockMonitorStatus:
            raise TypeError("status must be a TargetLockMonitorStatus")
        if fact is not None and type(fact) is not TargetLockFact:
            raise TypeError("fact must be a TargetLockFact or None")
        if not self._target_lock_monitoring:
            return

        normal_stop_reasons = {
            TargetLockMonitorReason.USER_STOP,
            TargetLockMonitorReason.EMERGENCY_STOP,
            TargetLockMonitorReason.QUIT,
            TargetLockMonitorReason.WINDOW_CLOSE,
            TargetLockMonitorReason.SHUTDOWN,
            TargetLockMonitorReason.SESSION_LIMIT_REACHED,
        }
        if status.state is TargetLockMonitorState.NOT_REQUESTED:
            status_text = "Unavailable"
        elif status.state is TargetLockMonitorState.VALIDATING:
            status_text = "Starting"
        elif status.state in {
            TargetLockMonitorState.WAITING,
            TargetLockMonitorState.READING,
        }:
            status_text = "Running"
        elif status.state is TargetLockMonitorState.STOPPING:
            status_text = "Stopping"
        elif status.state is TargetLockMonitorState.STOPPED:
            status_text = (
                "Stopped" if status.reason in normal_stop_reasons else "Unavailable"
            )
        else:
            status_text = "Unavailable"
        self._set_if_changed(self._target_lock_monitor_status_value, status_text)
        if fact is not None:
            self._set_if_changed(self._foreground_value, "Yes")
            self._set_if_changed(self._target_lock_monitor_fact_value, fact.state.value)
        elif status.state is not TargetLockMonitorState.READING:
            foreground_text = (
                "No"
                if status.reason is TargetLockMonitorReason.FOREGROUND_MISMATCH
                else "Unavailable"
            )
            self._set_if_changed(self._foreground_value, foreground_text)
            self._set_if_changed(self._target_lock_monitor_fact_value, "Unavailable")

    @staticmethod
    def _set_if_changed(label: QLabel, value: str) -> None:
        if label.text() != value:
            label.setText(value)

    def refresh(self) -> None:
        snapshot = self._engine.snapshot()
        self._mode_value.setText(snapshot.mode)
        self._automation_value.setText(snapshot.automation.value)
        self._memory_value.setText(
            "Connected" if snapshot.memory.connected else "Disconnected"
        )
        self._build_value.setText(
            f"{snapshot.memory.build_validation.value} — {snapshot.memory.build_label}"
        )
        self._build_detail_value.setText(snapshot.memory.detail)
        self._read_path_value.setText(
            f"{snapshot.memory.read_path_verification.value} — "
            f"{snapshot.memory.read_path_detail}"
        )
        observation = snapshot.memory.active_slot_observation
        target = snapshot.memory.target_lock_observation
        candidates = snapshot.memory.combo_signal_candidates
        inactive_candidates = snapshot.memory.inactive_combo_signal_candidates
        correlation = snapshot.memory.combo_correlation
        slot = (
            f" — Slot {observation.active_slot}"
            if observation.active_slot is not None
            else ""
        )
        if (
            observation.status is ActiveSlotObservationState.NOT_REQUESTED
            and (
                candidates.status is ComboSignalCandidateStatus.OBSERVED
                or inactive_candidates.status
                is InactiveComboSignalCandidateStatus.OBSERVED
                or correlation.status in (
                    ComboCorrelationStatus.MATCHED,
                    ComboCorrelationStatus.NOT_MATCHED,
                    ComboCorrelationStatus.CHANGED,
                    ComboCorrelationStatus.UNAVAILABLE,
                )
            )
        ):
            active_slot_text = (
                "Not separately requested or exposed. The complete active-party "
                "resolver was used internally for the candidate observation."
            )
        elif (
            observation.status is ActiveSlotObservationState.NOT_REQUESTED
            and (
                candidates.status is not ComboSignalCandidateStatus.NOT_REQUESTED
                or inactive_candidates.status
                is not InactiveComboSignalCandidateStatus.NOT_REQUESTED
                or correlation.status is not ComboCorrelationStatus.NOT_REQUESTED
            )
        ):
            active_slot_text = (
                "Not separately requested or exposed. The candidate path uses the "
                "complete active-party resolver when prerequisites permit."
            )
        elif (
            observation.status is ActiveSlotObservationState.NOT_REQUESTED
            and target.status is TargetLockObservationState.OBSERVED
        ):
            active_slot_text = (
                "Not separately requested or exposed. The complete active-party "
                "resolver was used internally for the target-lock diagnostic."
            )
        elif (
            observation.status is ActiveSlotObservationState.NOT_REQUESTED
            and target.status is not TargetLockObservationState.NOT_REQUESTED
        ):
            active_slot_text = (
                "Not separately requested or exposed. The target-lock path uses "
                "the complete active-party resolver when prerequisites permit."
            )
        else:
            active_slot_text = (
                f"{observation.status.value}{slot}. "
                f"{observation.evidence} {observation.reason}"
            )
        self._active_slot_value.setText(active_slot_text)
        if target.target_present is True:
            target_summary = " — stable target present"
        elif target.target_present is False:
            target_summary = " — no target"
        else:
            target_summary = ""
        self._target_lock_value.setText(
            f"{target.status.value}{target_summary}. "
            f"{target.evidence} {target.reason}"
        )
        combo = snapshot.memory.combo_verification
        summaries = {
            ComboVerifierStatus.NOT_REQUESTED: "Not requested",
            ComboVerifierStatus.CONFIRMED: (
                "Confirmed — expected component class and active-member ownership"
            ),
            ComboVerifierStatus.DIFFERENT: (
                "Different — stable component evidence did not satisfy the prerequisite"
            ),
            ComboVerifierStatus.UNAVAILABLE: (
                "Unavailable — evidence could not be read completely"
            ),
            ComboVerifierStatus.REFUSED: "Refused — candidate evidence was not accepted",
            ComboVerifierStatus.ERROR: "Error — verification could not complete safely",
        }
        summary = summaries[combo.status]
        if combo.geometry_state is ComboGeometryState.NON_DISCRIMINATING:
            summary = "Refused — candidate FName geometry was not discriminating"
        elif combo.reason is ComboVerifierReason.DIFFERENT_CLASS:
            summary = "Different — stable component class did not match the expected class"
        elif combo.reason is ComboVerifierReason.OWNERSHIP_DIFFERENT:
            summary = "Different — immediate owner was not the active party member"
        sample_change = (
            f" Sample change: {combo.sample_change.value}."
            if combo.sample_change is not None
            else ""
        )
        if (
            combo.status is ComboVerifierStatus.NOT_REQUESTED
            and candidates.status is ComboSignalCandidateStatus.OBSERVED
        ):
            combo_component_text = (
                "Confirmed internally for this candidate observation. The complete "
                "component prerequisite passed, but no separate verifier result is "
                "exposed; combat and signal state remain unavailable."
            )
        elif (
            combo.status is ComboVerifierStatus.NOT_REQUESTED
            and inactive_candidates.status
            is InactiveComboSignalCandidateStatus.OBSERVED
        ):
            combo_component_text = (
                "Not separately requested or inspected. This inactive-slot "
                "observation proved only the selected inactive member's component; "
                "the active component was not followed."
            )
        elif (
            combo.status is ComboVerifierStatus.NOT_REQUESTED
            and correlation.scope is ComboCorrelationScope.ACTIVE_COMPONENT
        ):
            if correlation.status in (
                ComboCorrelationStatus.MATCHED,
                ComboCorrelationStatus.NOT_MATCHED,
            ):
                combo_component_text = (
                    "Proved internally for this categorical active-component result. "
                    "No component or candidate evidence is exposed."
                )
            else:
                combo_component_text = (
                    "The categorical active-component path ran internally, but no "
                    "stable pair was accepted. No private evidence is exposed."
                )
        elif (
            combo.status is ComboVerifierStatus.NOT_REQUESTED
            and correlation.scope is ComboCorrelationScope.SELECTED_INACTIVE
        ):
            if correlation.status in (
                ComboCorrelationStatus.MATCHED,
                ComboCorrelationStatus.NOT_MATCHED,
            ):
                combo_component_text = (
                    "Proved internally only for the selected inactive component. "
                    "No component or candidate evidence is exposed."
                )
            else:
                combo_component_text = (
                    "The categorical selected-inactive path ran internally, but no "
                    "stable pair was accepted. No private evidence is exposed."
                )
        elif (
            combo.status is ComboVerifierStatus.NOT_REQUESTED
            and correlation.status is not ComboCorrelationStatus.NOT_REQUESTED
        ):
            combo_component_text = (
                "No stable component or pair was accepted. Categorical failure "
                "details expose no observation scope or private evidence."
            )
        else:
            combo_component_text = (
                f"{summary}. This proves only the component prerequisite; combat and "
                f"signal state remain unavailable. Reason: {combo.reason.value}."
                f"{sample_change}"
            )
        self._combo_component_value.setText(combo_component_text)
        candidate_values = ""
        if (
            candidates.status is ComboSignalCandidateStatus.OBSERVED
            and candidates.candidate_a is not None
            and candidates.candidate_b is not None
        ):
            candidate_values = (
                f" Candidate A: {candidates.candidate_a}; "
                f"Candidate B: {candidates.candidate_b}."
            )
        if correlation.status is not ComboCorrelationStatus.NOT_REQUESTED:
            self._combo_signal_candidates_value.setText(
                "Withheld — numeric candidates are not published in categorical "
                "correlation mode."
            )
        else:
            self._combo_signal_candidates_value.setText(
                f"{candidates.status.value} — {candidates.reason.value}."
                f"{candidate_values} These signed values are uninterpreted candidates; "
                "authoritative signal/combat state and automation remain unavailable."
            )
        inactive_values = ""
        if (
            inactive_candidates.status is InactiveComboSignalCandidateStatus.OBSERVED
            and inactive_candidates.selected_party_slot is not None
            and inactive_candidates.candidate_a is not None
            and inactive_candidates.candidate_b is not None
        ):
            inactive_values = (
                f" Slot {inactive_candidates.selected_party_slot}; "
                f"Candidate A: {inactive_candidates.candidate_a}; "
                f"Candidate B: {inactive_candidates.candidate_b}."
            )
        if correlation.status is not ComboCorrelationStatus.NOT_REQUESTED:
            self._inactive_combo_signal_candidates_value.setText(
                "Withheld — numeric candidates and the selected slot are not "
                "published in categorical correlation mode."
            )
        else:
            self._inactive_combo_signal_candidates_value.setText(
                f"{inactive_candidates.status.value} — "
                f"{inactive_candidates.reason.value}.{inactive_values} "
                "Values are uninterpreted and do not establish R/Tag Combo semantics. "
                "On success, the selected inactive member's complete component proof "
                "ran internally; authoritative state, automation, and input remain unavailable."
            )
        scope = (
            f" Scope: {correlation.scope.value}."
            if correlation.scope is not ComboCorrelationScope.NOT_OBSERVED
            else ""
        )
        self._combo_correlation_value.setText(
            f"{correlation.status.value} — {correlation.reason.value}.{scope} "
            "A match means only that the stable pair matched one previously "
            "observed somewhere in this exact-build scope. This metadata-only "
            "category identifies no prompt, key, hero, banner, readiness, cooldown, "
            "switching, combat state, actionability, or automation state."
        )
        armed = snapshot.memory.armed_inactive_combo
        global_hotkeys = snapshot.global_hotkeys
        global_mode = (
            global_hotkeys.registration
            is not GlobalHotkeyRegistrationState.NOT_REQUESTED
        )
        if armed.state is ArmedInactiveComboState.NOT_REQUESTED:
            armed_text = "Not requested. No armed timer or foreground gate exists."
        elif armed.state is ArmedInactiveComboState.VALIDATING:
            armed_text = "Validating metadata and exact process identity."
        elif armed.state is ArmedInactiveComboState.READY:
            if global_mode:
                armed_text = (
                    "Ready for exactly one global F7 observation request on the "
                    "selected inactive slot. Local Arm authority is disabled. The "
                    "original 60-second validated-handle window is unchanged."
                )
            else:
                armed_text = (
                    "Ready for exactly one Arm action on the selected inactive slot. "
                    "The validated-handle window is "
                    "60 seconds and has no polling display. Press Arm once, then "
                    "return DragonSword to the foreground."
                )
        elif armed.state is ArmedInactiveComboState.COUNTDOWN:
            armed_text = (
                "Countdown — exactly 2 seconds for the selected inactive slot. "
                "Return DragonSword to the foreground. "
                "Keep the visible banner present when the single cue sounds and for "
                "at least one second afterward."
            )
        elif armed.state is ArmedInactiveComboState.RUNNING:
            armed_text = (
                "Running the single bounded transaction. No second Arm or retry is available."
            )
        elif armed.state is ArmedInactiveComboState.COMPLETED:
            armed_text = (
                f"Completed — {armed.proof_stability.value}; inactive Slot "
                f"{armed.selected_party_slot}; Candidate A: {armed.candidate_a}; "
                f"Candidate B: {armed.candidate_b}; total transaction: "
                f"{armed.transaction_ms} ms. Values remain uninterpreted and do "
                "not establish R/Tag Combo semantics."
            )
        else:
            armed_text = (
                f"{armed.state.value} — {armed.reason.value}. Foreground gate: "
                f"{armed.foreground_status.value}; cue: {armed.cue_status.value}. "
                "No values were retained, and this invocation cannot be armed again."
            )
        self._armed_inactive_combo_value.setText(armed_text)
        if self._basic_attack_mode:
            control_name = (
                "BASIC_ATTACK assist" if self._basic_attack_assist else "dry-run"
            )
            registration_detail = {
                GlobalHotkeyRegistrationState.NOT_REQUESTED: (
                    "Global F9, F10, and F8 are not registered"
                ),
                GlobalHotkeyRegistrationState.REQUESTED: (
                    "Waiting for current monitor and UI readiness"
                ),
                GlobalHotkeyRegistrationState.REGISTERED: (
                    "Global F9, F10, and F8 are registered with no repeat"
                ),
                GlobalHotkeyRegistrationState.REFUSED: (
                    f"One or more {control_name} controls were refused"
                ),
                GlobalHotkeyRegistrationState.ERROR: (
                    f"{control_name.capitalize()} control registration or cleanup failed"
                ),
            }[global_hotkeys.registration]
            trigger_detail = {
                GlobalHotkeyTriggerState.NOT_REQUESTED: "Not requested",
                GlobalHotkeyTriggerState.WAITING: "Waiting for F8, F9, or F10",
                GlobalHotkeyTriggerState.ACCEPTED: (
                    f"A {control_name} control request was accepted"
                ),
                GlobalHotkeyTriggerState.REFUSED: (
                    f"A {control_name} control request was refused"
                ),
                GlobalHotkeyTriggerState.CONSUMED: (
                    f"{control_name.capitalize()} global controls were disarmed"
                ),
            }[global_hotkeys.trigger]
            self._global_hotkey_value.setText(
                f"Registration: {global_hotkeys.registration.value} — "
                f"{registration_detail}. Trigger: {global_hotkeys.trigger.value} — "
                f"{trigger_detail}."
            )
        else:
            self._global_hotkey_value.setText(
                f"Registration: {global_hotkeys.registration.value} — "
                f"{global_hotkeys.registration_reason.value}. Trigger: "
                f"{global_hotkeys.trigger.value} — "
                f"{global_hotkeys.trigger_reason.value}."
            )
        self._arm_button.setVisible(not global_mode and not self._basic_attack_mode)
        self._cancel_button.setVisible(not self._basic_attack_mode)
        self._global_instructions.setVisible(
            global_mode and not self._basic_attack_mode
        )
        self._arm_button.setEnabled(
            not global_mode
            and self._armed_controls_ready
            and armed.state is ArmedInactiveComboState.READY
        )
        self._cancel_button.setEnabled(
            self._armed_controls_ready
            and armed.state
            in {ArmedInactiveComboState.READY, ArmedInactiveComboState.COUNTDOWN}
        )
        self._state_value.setText(
            "Available" if snapshot.memory.state_available else "Unavailable"
        )
        self._state_value.setToolTip(snapshot.memory.detail)
        self._input_value.setText(
            (
                "BASIC_ATTACK only" if snapshot.input_available else "Unavailable"
            )
            if self._basic_attack_assist
            else (
                "Available" if snapshot.input_available else "Disabled / not implemented"
            )
        )
        self._allowlist_value.setText(
            ", ".join(snapshot.allowed_inputs) if snapshot.allowed_inputs else "None"
        )
        self._hotkey_value.setText(snapshot.hotkey_scope)
        self._event_value.setText(snapshot.last_event)
        if self._basic_attack_assist:
            assist = self._engine.basic_attack_assist_status()
            self._set_if_changed(
                self._dry_run_decision_value,
                assist.decision_reason.value,
            )
            self._set_if_changed(
                self._dry_run_count_value,
                f"{assist.action_count} / {assist.action_limit}",
            )
            self._set_if_changed(
                self._dry_run_proposal_value,
                (
                    "Executing"
                    if assist.action_executing
                    else "Available"
                    if assist.current_action_available
                    else "Unavailable"
                ),
            )
            self._set_if_changed(
                self._session_bound_value,
                (
                    "Reached"
                    if assist.session_bound_reached
                    else "Active"
                    if assist.session_bound_active
                    else "Unavailable"
                ),
            )
            self._set_if_changed(
                self._assist_interval_value,
                f"{assist.action_interval_ms} ms",
            )
            self._set_if_changed(
                self._assist_action_ceiling_value,
                str(assist.action_limit),
            )
            duration_seconds = assist.enabled_duration_ceiling_seconds
            duration_text = (
                f"{duration_seconds // 60} minutes"
                if duration_seconds % 60 == 0
                else f"{duration_seconds} seconds"
            )
            self._set_if_changed(
                self._assist_duration_ceiling_value,
                duration_text,
            )
        elif self._controlled_basic_attack_once:
            controlled = self._engine.controlled_basic_attack_status()
            self._set_if_changed(
                self._dry_run_decision_value,
                controlled.decision_reason.value,
            )
            self._set_if_changed(
                self._dry_run_count_value,
                f"{controlled.action_count} / {controlled.action_limit}",
            )
            self._set_if_changed(
                self._dry_run_proposal_value,
                "Available" if controlled.current_action_available else "Unavailable",
            )
        elif self._dry_run_basic_attack:
            dry_run = self._engine.dry_run_status()
            self._set_if_changed(self._dry_run_decision_value, dry_run.decision_reason.value)
            self._set_if_changed(
                self._dry_run_count_value,
                f"{dry_run.proposal_count} / {dry_run.proposal_limit}",
            )
            self._set_if_changed(
                self._dry_run_proposal_value,
                (
                    "Available — would perform BASIC_ATTACK"
                    if dry_run.proposal_available
                    else "Unavailable"
                ),
            )

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt API)
        if not self._close_handled:
            self._close_handled = True
            if self._shutdown_callback is not None:
                self._shutdown_callback()
            elif self._shutdown_on_close:
                self._engine.shutdown()
        event.accept()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 (Qt API)
        super().showEvent(event)
        if self._ui_ready_queued:
            return
        self._ui_ready_queued = True
        QMetaObject.invokeMethod(
            self,
            "_notify_event_loop_ready",
            Qt.ConnectionType.QueuedConnection,
        )

    @Slot()
    def _notify_event_loop_ready(self) -> None:
        self._armed_controls_ready = True
        self._engine.armed_ui_ready()
        self._engine.global_hotkey_ui_ready()
        if self._basic_attack_mode:
            self._engine.dry_run_ui_ready()
        self.refresh()

    def _apply_style(self) -> None:
        apply_interface_preferences(self, self._preferences)
