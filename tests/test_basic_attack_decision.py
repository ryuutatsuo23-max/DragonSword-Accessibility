from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError, fields, replace
from pathlib import Path
import sys
import unittest

from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.models import (
    AutomationControlFact,
    AutomationRequest,
    AutomationState,
    AutomationTransition,
    AutomationTransitionReason,
    BasicAttackDecision,
    BasicAttackDecisionContext,
    BasicAttackDecisionReason,
    BasicAttackDecisionStatus,
    BasicAttackPolicy,
    BasicAttackProposal,
    CadenceFactState,
    CadenceState,
    CombatAction,
    EngineSnapshot,
    ForegroundFact,
    ForegroundFactState,
    SafetySessionFact,
    SafetySessionFactState,
    TargetLockFact,
    TargetLockFactState,
)
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.memory import BuildValidationMemoryService


NOW_NS = 10_000


def valid_control(**changes: object) -> AutomationControlFact:
    value = AutomationControlFact(
        AutomationState.ENABLED,
        AutomationRequest.NONE,
        automation_generation=11,
        emergency_generation=12,
        shutdown_requested=False,
    )
    return replace(value, **changes)


def valid_policy(**changes: object) -> BasicAttackPolicy:
    value = BasicAttackPolicy(
        accepted=True,
        policy_generation=13,
        target_maximum_age_ns=100,
        foreground_maximum_age_ns=50,
        proposal_maximum_age_ns=25,
    )
    return replace(value, **changes)


def valid_context(**changes: object) -> BasicAttackDecisionContext:
    value = BasicAttackDecisionContext(
        now_ns=NOW_NS,
        control=valid_control(),
        policy=valid_policy(),
        safety_session=SafetySessionFact(
            SafetySessionFactState.ACCEPTED,
            automation_generation=11,
            session_generation=14,
            monitor_generation=15,
            hotkey_generation=16,
            emergency_generation=12,
            input_generation=17,
        ),
        target_lock=TargetLockFact(
            TargetLockFactState.PRESENT,
            observed_at_ns=NOW_NS - 100,
            session_generation=14,
            monitor_generation=15,
            transaction_generation=18,
        ),
        foreground=ForegroundFact(
            ForegroundFactState.MATCHED,
            checked_at_ns=NOW_NS - 50,
            session_generation=14,
            monitor_generation=15,
        ),
        cadence=CadenceState(
            CadenceFactState.DUE,
            current_time_ns=NOW_NS,
            next_due_at_ns=NOW_NS,
            policy_generation=13,
            attempt_generation=19,
        ),
    )
    return replace(value, **changes)


class ExplodingDependency:
    def __getattribute__(self, name: str) -> object:
        raise AssertionError(f"pure method touched dependency {name}")


class DerivedAutomationControlFact(AutomationControlFact):
    pass


class DerivedDecisionContext(BasicAttackDecisionContext):
    pass


class AutomationReducerTests(unittest.TestCase):
    def reduce(
        self,
        control: AutomationControlFact,
        prerequisites_accepted: bool = False,
    ) -> AutomationTransition:
        return CombatEngine.reduce_automation(
            control,
            prerequisites_accepted=prerequisites_accepted,
        )

    def test_default_unavailable_with_unaccepted_prerequisites_is_refused(self) -> None:
        transition = self.reduce(
            valid_control(
                automation_state=AutomationState.UNAVAILABLE,
                request=AutomationRequest.NONE,
                automation_generation=0,
                emergency_generation=0,
            )
        )
        self.assertEqual(
            transition,
            AutomationTransition(
                AutomationState.UNAVAILABLE,
                AutomationTransitionReason.DEPENDENCIES_UNAVAILABLE,
                0,
                0,
                False,
            ),
        )

    def test_toggle_refused_without_prerequisites(self) -> None:
        transition = self.reduce(
            valid_control(
                automation_state=AutomationState.DISABLED,
                request=AutomationRequest.TOGGLE,
            )
        )
        self.assertIs(transition.automation_state, AutomationState.UNAVAILABLE)
        self.assertIs(
            transition.reason, AutomationTransitionReason.DEPENDENCIES_UNAVAILABLE
        )
        self.assertEqual(transition.automation_generation, 11)

    def test_synthetic_enable_creates_generation_but_no_proposal(self) -> None:
        transition = self.reduce(
            valid_control(
                automation_state=AutomationState.DISABLED,
                request=AutomationRequest.TOGGLE,
            ),
            True,
        )
        self.assertIs(transition.automation_state, AutomationState.ENABLED)
        self.assertIs(transition.reason, AutomationTransitionReason.ENABLED)
        self.assertEqual(transition.automation_generation, 12)
        self.assertFalse(hasattr(transition, "proposal"))

    def test_toggle_from_enabled_disables_and_invalidates(self) -> None:
        transition = self.reduce(
            valid_control(request=AutomationRequest.TOGGLE), True
        )
        self.assertIs(transition.automation_state, AutomationState.DISABLED)
        self.assertEqual(transition.automation_generation, 12)

    def test_emergency_stop_and_quit_precedence(self) -> None:
        emergency = self.reduce(
            valid_control(request=AutomationRequest.EMERGENCY_STOP), True
        )
        self.assertEqual(
            (
                emergency.automation_state,
                emergency.automation_generation,
                emergency.emergency_generation,
                emergency.shutdown_requested,
            ),
            (AutomationState.DISABLED, 12, 13, False),
        )
        quit_request = self.reduce(
            valid_control(request=AutomationRequest.QUIT), True
        )
        self.assertEqual(quit_request.automation_generation, 12)
        self.assertTrue(quit_request.shutdown_requested)
        quit_transition = self.reduce(
            valid_control(
                request=AutomationRequest.EMERGENCY_STOP,
                shutdown_requested=True,
            ),
            True,
        )
        self.assertIs(quit_transition.reason, AutomationTransitionReason.SHUTDOWN)
        self.assertTrue(quit_transition.shutdown_requested)
        self.assertEqual(quit_transition.automation_generation, 11)
        self.assertEqual(quit_transition.emergency_generation, 12)

    def test_reduced_none_fact_is_stable_and_shutdown_is_terminal(self) -> None:
        first = self.reduce(valid_control(), True)
        self.assertIs(first.automation_state, AutomationState.ENABLED)
        self.assertIs(first.reason, AutomationTransitionReason.PRESERVED)
        repeated = self.reduce(
            AutomationControlFact(
                first.automation_state,
                AutomationRequest.NONE,
                first.automation_generation,
                first.emergency_generation,
                first.shutdown_requested,
            ),
            True,
        )
        self.assertEqual(repeated.automation_generation, first.automation_generation)
        refused = self.reduce(valid_control(), False)
        self.assertIs(refused.automation_state, AutomationState.UNAVAILABLE)
        self.assertIs(
            refused.reason, AutomationTransitionReason.DEPENDENCIES_UNAVAILABLE
        )
        stale_after_quit = self.reduce(
            valid_control(request=AutomationRequest.TOGGLE, shutdown_requested=True),
            True,
        )
        self.assertIs(stale_after_quit.reason, AutomationTransitionReason.SHUTDOWN)
        self.assertEqual(stale_after_quit.automation_generation, 11)

    def test_replayed_controls_cannot_revive_invalidated_generations(
        self,
    ) -> None:
        toggle = valid_control(
            automation_state=AutomationState.DISABLED,
            request=AutomationRequest.TOGGLE,
        )
        self.assertEqual(self.reduce(toggle, True), self.reduce(toggle, True))

        emergency = self.reduce(
            valid_control(request=AutomationRequest.EMERGENCY_STOP), True
        )
        stale_enable = self.reduce(toggle, True)
        stale_control = AutomationControlFact(
            stale_enable.automation_state,
            AutomationRequest.NONE,
            stale_enable.automation_generation,
            stale_enable.emergency_generation,
            stale_enable.shutdown_requested,
        )
        context = valid_context(control=stale_control)
        context = replace(
            context,
            safety_session=replace(
                context.safety_session,
                emergency_generation=emergency.emergency_generation,
            ),
        )
        decision = CombatEngine.decide_basic_attack(context)
        self.assertIs(decision.status, BasicAttackDecisionStatus.NO_PROPOSAL)
        self.assertIs(decision.reason, BasicAttackDecisionReason.MALFORMED_FACTS)

        disabled = self.reduce(
            valid_control(request=AutomationRequest.TOGGLE), True
        )
        stale_context = valid_context()
        stale_context = replace(
            stale_context,
            safety_session=replace(
                stale_context.safety_session,
                automation_generation=disabled.automation_generation,
            ),
        )
        stale_decision = CombatEngine.decide_basic_attack(stale_context)
        self.assertIs(
            stale_decision.status, BasicAttackDecisionStatus.NO_PROPOSAL
        )
        self.assertIs(
            stale_decision.reason, BasicAttackDecisionReason.MALFORMED_FACTS
        )

    def test_invalid_states_generations_and_prerequisite_type_fail_closed(self) -> None:
        invalid = (
            valid_control(automation_state="enabled"),
            valid_control(request="toggle"),
            valid_control(automation_generation=True),
            valid_control(automation_generation=-1),
            valid_control(emergency_generation=True),
            valid_control(emergency_generation=-1),
            DerivedAutomationControlFact(
                AutomationState.ENABLED,
                AutomationRequest.NONE,
                11,
                12,
                False,
            ),
        )
        for control in invalid:
            with self.subTest(control=control):
                transition = self.reduce(control)  # type: ignore[arg-type]
                self.assertIs(transition.automation_state, AutomationState.UNAVAILABLE)
                self.assertIs(
                    transition.reason, AutomationTransitionReason.INVALID_CONTROL
                )
        transition = CombatEngine.reduce_automation(
            valid_control(request=AutomationRequest.TOGGLE),
            prerequisites_accepted=1,  # type: ignore[arg-type]
        )
        self.assertIs(transition.reason, AutomationTransitionReason.INVALID_CONTROL)

    def test_production_toggle_still_refuses(self) -> None:
        engine = CombatEngine(BuildValidationMemoryService(), DisabledInputService())
        try:
            self.assertFalse(engine.request_automation_toggle())
            snapshot = engine.snapshot()
            self.assertIs(snapshot.automation, AutomationState.UNAVAILABLE)
            self.assertTrue(snapshot.last_event.startswith("F8 refused"))
        finally:
            engine.shutdown()


class BasicAttackDecisionTests(unittest.TestCase):
    def assert_no(
        self,
        context: object,
        reason: BasicAttackDecisionReason,
    ) -> None:
        decision = CombatEngine.decide_basic_attack(context)  # type: ignore[arg-type]
        self.assertIs(decision.status, BasicAttackDecisionStatus.NO_PROPOSAL)
        self.assertIs(decision.reason, reason)
        self.assertIsNone(decision.proposal)

    def test_exactly_one_valid_basic_attack_proposal(self) -> None:
        decision = CombatEngine.decide_basic_attack(valid_context())
        self.assertIs(decision.status, BasicAttackDecisionStatus.PROPOSED)
        self.assertIs(
            decision.reason, BasicAttackDecisionReason.BASIC_ATTACK_PROPOSED
        )
        self.assertIsNotNone(decision.proposal)
        assert decision.proposal is not None
        self.assertIs(decision.proposal.action, CombatAction.BASIC_ATTACK)
        self.assertEqual(list(CombatAction), [CombatAction.BASIC_ATTACK])
        self.assertFalse(hasattr(decision, "proposals"))

    def test_proposal_expiry_and_all_generation_fields(self) -> None:
        proposal = CombatEngine.decide_basic_attack(valid_context()).proposal
        self.assertEqual(
            proposal,
            BasicAttackProposal(
                CombatAction.BASIC_ATTACK,
                created_at_ns=NOW_NS,
                expires_at_ns=NOW_NS + 25,
                policy_generation=13,
                automation_generation=11,
                emergency_generation=12,
                session_generation=14,
                monitor_generation=15,
                transaction_generation=18,
                hotkey_generation=16,
                input_generation=17,
                attempt_generation=19,
            ),
        )

    def test_control_precedence_and_startup_states(self) -> None:
        cases = (
            (
                valid_control(shutdown_requested=True),
                BasicAttackDecisionReason.SHUTDOWN,
            ),
            (
                valid_control(request=AutomationRequest.QUIT),
                BasicAttackDecisionReason.SHUTDOWN,
            ),
            (
                valid_control(request=AutomationRequest.EMERGENCY_STOP),
                BasicAttackDecisionReason.EMERGENCY_STOPPED,
            ),
            (
                valid_control(automation_state=AutomationState.UNAVAILABLE),
                BasicAttackDecisionReason.DEPENDENCIES_UNAVAILABLE,
            ),
            (
                valid_control(automation_state=AutomationState.DISABLED),
                BasicAttackDecisionReason.AUTOMATION_DISABLED,
            ),
        )
        for control, reason in cases:
            with self.subTest(reason=reason):
                self.assert_no(valid_context(control=control), reason)

    def test_decision_gate_precedence_is_fixed(self) -> None:
        base = valid_context()
        target_absent = replace(
            base.target_lock,
            state=TargetLockFactState.ABSENT,
            observed_at_ns=NOW_NS - 101,
        )
        foreground_mismatch = replace(
            base.foreground,
            state=ForegroundFactState.NOT_FOREGROUND,
            checked_at_ns=NOW_NS - 51,
        )
        cases = (
            (
                replace(
                    base,
                    control=valid_control(
                        automation_state=AutomationState.UNAVAILABLE,
                        request=AutomationRequest.EMERGENCY_STOP,
                        shutdown_requested=True,
                    ),
                    policy=None,
                ),
                BasicAttackDecisionReason.SHUTDOWN,
            ),
            (
                replace(
                    base,
                    control=valid_control(
                        automation_state=AutomationState.UNAVAILABLE,
                        request=AutomationRequest.EMERGENCY_STOP,
                    ),
                    policy=None,
                ),
                BasicAttackDecisionReason.EMERGENCY_STOPPED,
            ),
            (
                replace(
                    base,
                    control=valid_control(automation_state=AutomationState.UNAVAILABLE),
                    policy=None,
                ),
                BasicAttackDecisionReason.DEPENDENCIES_UNAVAILABLE,
            ),
            (
                replace(base, policy=object(), safety_session=object()),
                BasicAttackDecisionReason.POLICY_INVALID,
            ),
            (
                replace(
                    base,
                    control=valid_control(request=AutomationRequest.TOGGLE),
                    safety_session=replace(
                        base.safety_session, state=SafetySessionFactState.CHANGED
                    ),
                ),
                BasicAttackDecisionReason.MALFORMED_FACTS,
            ),
            (
                replace(
                    base,
                    safety_session=replace(
                        base.safety_session, state=SafetySessionFactState.CHANGED
                    ),
                    target_lock=target_absent,
                ),
                BasicAttackDecisionReason.SESSION_CHANGED,
            ),
            (
                replace(
                    base,
                    target_lock=target_absent,
                    foreground=foreground_mismatch,
                ),
                BasicAttackDecisionReason.TARGET_ABSENT,
            ),
            (
                replace(
                    base,
                    target_lock=replace(
                        base.target_lock, observed_at_ns=NOW_NS - 101
                    ),
                    foreground=foreground_mismatch,
                ),
                BasicAttackDecisionReason.TARGET_STALE,
            ),
            (
                replace(base, foreground=foreground_mismatch),
                BasicAttackDecisionReason.FOREGROUND_MISMATCH,
            ),
            (
                replace(
                    base,
                    foreground=replace(
                        base.foreground, checked_at_ns=NOW_NS - 51
                    ),
                    cadence=replace(
                        base.cadence, state=CadenceFactState.UNAVAILABLE
                    ),
                ),
                BasicAttackDecisionReason.FOREGROUND_STALE,
            ),
        )
        for context, reason in cases:
            with self.subTest(reason=reason):
                self.assert_no(context, reason)

    def test_missing_unaccepted_and_invalid_policy(self) -> None:
        self.assert_no(
            valid_context(policy=None), BasicAttackDecisionReason.POLICY_UNAVAILABLE
        )
        self.assert_no(
            valid_context(policy=valid_policy(accepted=False)),
            BasicAttackDecisionReason.POLICY_UNAVAILABLE,
        )
        self.assert_no(
            valid_context(policy=object()), BasicAttackDecisionReason.POLICY_INVALID
        )
        for field_name in (
            "policy_generation",
            "target_maximum_age_ns",
            "foreground_maximum_age_ns",
            "proposal_maximum_age_ns",
        ):
            for value in (0, -1, True, "100"):
                with self.subTest(field=field_name, value=value):
                    self.assert_no(
                        valid_context(
                            policy=valid_policy(**{field_name: value})
                        ),
                        BasicAttackDecisionReason.POLICY_INVALID,
                    )

    def test_every_safety_session_failure_is_distinct(self) -> None:
        reasons = {
            SafetySessionFactState.CHANGED: BasicAttackDecisionReason.SESSION_CHANGED,
            SafetySessionFactState.UNAVAILABLE: BasicAttackDecisionReason.SESSION_UNAVAILABLE,
            SafetySessionFactState.REFUSED: BasicAttackDecisionReason.SESSION_REFUSED,
            SafetySessionFactState.ERROR: BasicAttackDecisionReason.SESSION_ERROR,
        }
        for state, reason in reasons.items():
            with self.subTest(state=state):
                context = valid_context()
                self.assert_no(
                    replace(
                        context,
                        safety_session=replace(context.safety_session, state=state),
                    ),
                    reason,
                )

    def test_every_target_state_and_freshness_boundary(self) -> None:
        reasons = {
            TargetLockFactState.ABSENT: BasicAttackDecisionReason.TARGET_ABSENT,
            TargetLockFactState.CHANGED: BasicAttackDecisionReason.TARGET_CHANGED,
            TargetLockFactState.UNAVAILABLE: BasicAttackDecisionReason.TARGET_UNAVAILABLE,
            TargetLockFactState.REFUSED: BasicAttackDecisionReason.TARGET_REFUSED,
            TargetLockFactState.ERROR: BasicAttackDecisionReason.TARGET_ERROR,
        }
        for state, reason in reasons.items():
            with self.subTest(state=state):
                context = valid_context()
                self.assert_no(
                    replace(
                        context,
                        target_lock=replace(context.target_lock, state=state),
                    ),
                    reason,
                )
        boundary = valid_context()
        self.assertIs(
            CombatEngine.decide_basic_attack(boundary).status,
            BasicAttackDecisionStatus.PROPOSED,
        )
        self.assert_no(
            replace(
                boundary,
                target_lock=replace(
                    boundary.target_lock, observed_at_ns=NOW_NS - 101
                ),
            ),
            BasicAttackDecisionReason.TARGET_STALE,
        )
        self.assert_no(
            replace(
                boundary,
                target_lock=replace(
                    boundary.target_lock, observed_at_ns=NOW_NS + 1
                ),
            ),
            BasicAttackDecisionReason.MALFORMED_FACTS,
        )

    def test_every_foreground_state_and_freshness_boundary(self) -> None:
        reasons = {
            ForegroundFactState.NOT_FOREGROUND: BasicAttackDecisionReason.FOREGROUND_MISMATCH,
            ForegroundFactState.UNAVAILABLE: BasicAttackDecisionReason.FOREGROUND_UNAVAILABLE,
            ForegroundFactState.ERROR: BasicAttackDecisionReason.FOREGROUND_ERROR,
        }
        for state, reason in reasons.items():
            with self.subTest(state=state):
                context = valid_context()
                self.assert_no(
                    replace(
                        context,
                        foreground=replace(context.foreground, state=state),
                    ),
                    reason,
                )
        boundary = valid_context()
        self.assertIs(
            CombatEngine.decide_basic_attack(boundary).status,
            BasicAttackDecisionStatus.PROPOSED,
        )
        self.assert_no(
            replace(
                boundary,
                foreground=replace(
                    boundary.foreground, checked_at_ns=NOW_NS - 51
                ),
            ),
            BasicAttackDecisionReason.FOREGROUND_STALE,
        )
        self.assert_no(
            replace(
                boundary,
                foreground=replace(
                    boundary.foreground, checked_at_ns=NOW_NS + 1
                ),
            ),
            BasicAttackDecisionReason.MALFORMED_FACTS,
        )

    def test_cadence_states_and_due_boundary(self) -> None:
        context = valid_context()
        self.assert_no(
            replace(
                context,
                cadence=replace(context.cadence, state=CadenceFactState.UNAVAILABLE),
            ),
            BasicAttackDecisionReason.CADENCE_UNAVAILABLE,
        )
        self.assert_no(
            replace(
                context,
                cadence=replace(
                    context.cadence,
                    state=CadenceFactState.NOT_DUE,
                    next_due_at_ns=NOW_NS + 1,
                ),
            ),
            BasicAttackDecisionReason.CADENCE_NOT_DUE,
        )

    def test_contradictory_cadence_facts_are_malformed(self) -> None:
        context = valid_context()
        contradictions = (
            replace(
                context,
                cadence=replace(context.cadence, next_due_at_ns=NOW_NS + 1),
            ),
            replace(
                context,
                cadence=replace(context.cadence, state=CadenceFactState.NOT_DUE),
            ),
        )
        for contradiction in contradictions:
            with self.subTest(contradiction=contradiction):
                self.assert_no(
                    contradiction, BasicAttackDecisionReason.MALFORMED_FACTS
                )

    def test_matching_nonzero_emergency_generation_is_not_an_active_stop(self) -> None:
        decision = CombatEngine.decide_basic_attack(valid_context())
        self.assertIs(decision.status, BasicAttackDecisionStatus.PROPOSED)
        assert decision.proposal is not None
        self.assertEqual(decision.proposal.emergency_generation, 12)

    def test_synthetic_expiry_uses_unbounded_python_integer_arithmetic(self) -> None:
        now_ns = sys.maxsize
        context = valid_context(
            now_ns=now_ns,
            policy=valid_policy(proposal_maximum_age_ns=sys.maxsize),
        )
        context = replace(
            context,
            target_lock=replace(context.target_lock, observed_at_ns=now_ns - 100),
            foreground=replace(context.foreground, checked_at_ns=now_ns - 50),
            cadence=replace(
                context.cadence,
                current_time_ns=now_ns,
                next_due_at_ns=now_ns,
            ),
        )
        proposal = CombatEngine.decide_basic_attack(context).proposal
        self.assertIsNotNone(proposal)
        assert proposal is not None
        self.assertEqual(proposal.created_at_ns, now_ns)
        self.assertEqual(proposal.expires_at_ns, now_ns + sys.maxsize)
        self.assertGreater(proposal.expires_at_ns, proposal.created_at_ns)

    def test_each_shared_generation_mismatch_fails_closed(self) -> None:
        context = valid_context()
        mismatches = (
            replace(
                context,
                safety_session=replace(
                    context.safety_session, automation_generation=99
                ),
            ),
            replace(
                context,
                safety_session=replace(
                    context.safety_session, emergency_generation=99
                ),
            ),
            replace(
                context,
                target_lock=replace(context.target_lock, session_generation=99),
            ),
            replace(
                context,
                foreground=replace(context.foreground, session_generation=99),
            ),
            replace(
                context,
                target_lock=replace(context.target_lock, monitor_generation=99),
            ),
            replace(
                context,
                foreground=replace(context.foreground, monitor_generation=99),
            ),
            replace(
                context,
                cadence=replace(context.cadence, policy_generation=99),
            ),
            replace(context, now_ns=NOW_NS + 1),
        )
        for mismatch in mismatches:
            with self.subTest(mismatch=mismatch):
                self.assert_no(
                    mismatch, BasicAttackDecisionReason.MALFORMED_FACTS
                )

    def test_wrong_types_booleans_negative_generations_and_objects_fail_closed(self) -> None:
        context = valid_context()
        malformed = (
            object(),
            DerivedDecisionContext(**vars(context)),
            replace(context, control=object()),
            replace(context, safety_session=object()),
            replace(context, target_lock=object()),
            replace(context, foreground=object()),
            replace(context, cadence=object()),
            replace(context, now_ns=True),
            replace(context, now_ns=-1),
            replace(context, control=replace(context.control, request=object())),
            replace(
                context,
                safety_session=replace(context.safety_session, state=object()),
            ),
            replace(
                context,
                target_lock=replace(context.target_lock, state=object()),
            ),
            replace(
                context,
                foreground=replace(context.foreground, state=object()),
            ),
            replace(context, cadence=replace(context.cadence, state=object())),
            replace(
                context,
                control=replace(context.control, automation_generation=True),
            ),
            replace(
                context,
                target_lock=replace(context.target_lock, transaction_generation=-1),
            ),
            replace(
                context,
                target_lock=replace(context.target_lock, observed_at_ns=-1),
            ),
            replace(
                context,
                foreground=replace(context.foreground, checked_at_ns=-1),
            ),
            replace(
                context,
                cadence=replace(context.cadence, current_time_ns=-1),
            ),
            replace(
                context,
                cadence=replace(context.cadence, next_due_at_ns=-1),
            ),
            replace(
                context,
                safety_session=replace(context.safety_session, hotkey_generation=True),
            ),
            replace(
                context,
                safety_session=replace(context.safety_session, input_generation=-1),
            ),
            replace(
                context,
                cadence=replace(context.cadence, attempt_generation=True),
            ),
        )
        for value in malformed:
            with self.subTest(value=value):
                self.assert_no(value, BasicAttackDecisionReason.MALFORMED_FACTS)

    def test_all_public_automation_models_are_frozen(self) -> None:
        instances = (
            valid_control(),
            CombatEngine.reduce_automation(valid_control(), prerequisites_accepted=True),
            valid_policy(),
            valid_context().target_lock,
            valid_context().foreground,
            valid_context().safety_session,
            valid_context().cadence,
            valid_context(),
            CombatEngine.decide_basic_attack(valid_context()).proposal,
            CombatEngine.decide_basic_attack(valid_context()),
        )
        for instance in instances:
            with self.subTest(instance=instance):
                assert instance is not None
                with self.assertRaises(FrozenInstanceError):
                    setattr(instance, fields(instance)[0].name, None)

    def test_public_models_exclude_private_and_native_detail(self) -> None:
        public_models = (
            AutomationControlFact,
            AutomationTransition,
            BasicAttackPolicy,
            TargetLockFact,
            ForegroundFact,
            SafetySessionFact,
            CadenceState,
            BasicAttackDecisionContext,
            BasicAttackProposal,
            BasicAttackDecision,
        )
        names = {field.name.lower() for model in public_models for field in fields(model)}
        for forbidden in (
            "pid",
            "hwnd",
            "path",
            "digest",
            "pointer",
            "address",
            "handle",
            "bytes",
            "native_error",
            "hero",
            "party",
            "target_identity",
            "candidate",
        ):
            self.assertFalse(any(forbidden in name for name in names))


class AutomationIsolationTests(unittest.TestCase):
    def test_pure_methods_do_not_touch_any_attached_dependency(self) -> None:
        engine = object.__new__(CombatEngine)
        engine._memory_service = ExplodingDependency()
        engine._input_service = ExplodingDependency()
        engine._foreground_service = ExplodingDependency()
        engine._timer_service = ExplodingDependency()
        engine._qt_dependency = ExplodingDependency()
        engine._hotkey_service = ExplodingDependency()
        engine._native_dependency = ExplodingDependency()
        transition = engine.reduce_automation(
            valid_control(), prerequisites_accepted=True
        )
        decision = engine.decide_basic_attack(valid_context())
        self.assertIs(transition.reason, AutomationTransitionReason.PRESERVED)
        self.assertIs(decision.status, BasicAttackDecisionStatus.PROPOSED)

    def test_production_snapshot_and_disabled_input_contract_are_unchanged(self) -> None:
        self.assertEqual(
            [field.name for field in fields(EngineSnapshot)],
            [
                "mode",
                "automation",
                "memory",
                "input_available",
                "allowed_inputs",
                "hotkey_scope",
                "global_hotkeys",
                "last_event",
            ],
        )
        input_service = DisabledInputService()
        self.assertFalse(input_service.available)
        self.assertEqual(input_service.allowed_actions, frozenset())
        engine = CombatEngine(BuildValidationMemoryService(), input_service)
        try:
            snapshot = engine.snapshot()
            self.assertIs(snapshot.automation, AutomationState.UNAVAILABLE)
            self.assertFalse(snapshot.input_available)
            self.assertEqual(snapshot.allowed_inputs, ())
            self.assertEqual(
                snapshot.last_event,
                "Application initialized; no game access attempted.",
            )
        finally:
            engine.shutdown()

    def test_only_combat_engine_invokes_pure_automation_a_methods(self) -> None:
        root = Path(__file__).parents[1]
        for path in (root / "src" / "dragonsword_accessibility").rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            calls = [
                node.func.attr
                for node in ast.walk(ast.parse(source))
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"reduce_automation", "decide_basic_attack"}
            ]
            if path.name == "engine.py":
                self.assertEqual(calls.count("decide_basic_attack"), 1, path)
                self.assertEqual(calls.count("reduce_automation"), 3, path)
            else:
                self.assertEqual(calls, [], path)


if __name__ == "__main__":
    unittest.main()
