from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError, fields, replace
import inspect
from pathlib import Path
from threading import Thread
import unittest

from dragonsword_accessibility.models import (
    TargetLockFact,
    TargetLockFactState,
    TargetLockMonitorReason,
    TargetLockMonitorState,
    TargetLockMonitorStatus,
)
from dragonsword_accessibility.services.target_lock_monitor import (
    APPROVED_TARGET_LOCK_MONITOR_POLICY,
    TargetLockMonitorCoordinator,
    _ScheduledTickToken,
    _TargetLockMonitorPolicy,
)
from dragonsword_accessibility.services.target_lock_session_worker import (
    _CleanupOutcome,
    _CleanupRequest,
    _CleanupResult,
    _StartupRequest,
    _StartupResult,
    _TransactionRequest,
    _TransactionResult,
)


ROOT = Path(__file__).resolve().parents[1]
MAX_SAFE = (1 << 63) - 1


class FakeClock:
    def __init__(self, now_ns: int = 100) -> None:
        self.now_ns = now_ns
        self.error: Exception | None = None

    def __call__(self) -> int:
        if self.error is not None:
            raise self.error
        return self.now_ns


class FakeScheduler:
    def __init__(self) -> None:
        self.entries: list[tuple[int, _ScheduledTickToken, object]] = []
        self.cancelled: list[_ScheduledTickToken] = []
        self.accept: object = True
        self.error: Exception | None = None
        self.cancel_error: Exception | None = None

    def schedule(self, delay_ns: int, token: _ScheduledTickToken, callback: object) -> bool:
        if self.error is not None:
            raise self.error
        self.entries.append((delay_ns, token, callback))
        return self.accept  # type: ignore[return-value]

    def cancel(self, token: _ScheduledTickToken) -> None:
        self.cancelled.append(token)
        if self.cancel_error is not None:
            raise self.cancel_error

    @property
    def active(self) -> list[tuple[int, _ScheduledTickToken, object]]:
        return [entry for entry in self.entries if entry[1] not in self.cancelled]

    def fire(self, entry: tuple[int, _ScheduledTickToken, object] | None = None) -> None:
        selected = entry or self.active[-1]
        selected[2](selected[1])  # type: ignore[operator]


class FakeWorker:
    def __init__(self) -> None:
        self.start_result: object = True
        self.start_error: Exception | None = None
        self.submit_result: object = True
        self.submit_error: Exception | None = None
        self.stop_result: object = True
        self.stop_error: Exception | None = None
        self.inline_startup: object | None = None
        self.inline_transaction: object | None = None
        self.inline_cleanup = True
        self.start_calls = 0
        self.submit_calls = 0
        self.stop_calls = 0
        self.startup: tuple[_StartupRequest, object] | None = None
        self.transaction: tuple[_TransactionRequest, object] | None = None
        self.cleanup: tuple[_CleanupRequest, object] | None = None

    def start(self, request: _StartupRequest, callback: object) -> bool:
        self.start_calls += 1
        if self.start_error is not None:
            raise self.start_error
        self.startup = (request, callback)
        if self.inline_startup is not None:
            callback(self.inline_startup)  # type: ignore[operator]
        return self.start_result  # type: ignore[return-value]

    def submit(self, request: _TransactionRequest, callback: object) -> bool:
        self.submit_calls += 1
        if self.submit_error is not None:
            raise self.submit_error
        if self.transaction is not None:
            return False
        if self.submit_result is True:
            self.transaction = (request, callback)
        if self.inline_transaction is not None:
            callback(self.inline_transaction)  # type: ignore[operator]
        return self.submit_result  # type: ignore[return-value]

    def stop(self, request: _CleanupRequest, callback: object) -> bool:
        self.stop_calls += 1
        if self.stop_error is not None:
            raise self.stop_error
        self.cleanup = (request, callback)
        if self.inline_cleanup and self.stop_result is True:
            callback(_CleanupResult(  # type: ignore[operator]
                request.monitor_generation,
                request.session_generation,
                _CleanupOutcome.COMPLETED,
            ))
        return self.stop_result  # type: ignore[return-value]

    def deliver_start(self, reason: TargetLockMonitorReason = TargetLockMonitorReason.WAITING) -> _StartupResult:
        if self.startup is None:
            raise AssertionError("startup was not requested")
        request, callback = self.startup
        result = _StartupResult(request.monitor_generation, request.session_generation, reason)
        callback(result)  # type: ignore[operator]
        return result

    def deliver_transaction(
        self,
        reason: TargetLockMonitorReason = TargetLockMonitorReason.TARGET_PRESENT,
        fact_state: TargetLockFactState | None = TargetLockFactState.PRESENT,
        completed_at_ns: int | None = None,
    ) -> _TransactionResult:
        if self.transaction is None:
            raise AssertionError("transaction was not requested")
        request, callback = self.transaction
        self.transaction = None
        result = _TransactionResult(
            request.monitor_generation,
            request.session_generation,
            request.transaction_generation,
            request.started_at_ns if completed_at_ns is None else completed_at_ns,
            reason,
            fact_state,
        )
        callback(result)  # type: ignore[operator]
        return result

    def deliver_cleanup(self, outcome: _CleanupOutcome = _CleanupOutcome.COMPLETED) -> _CleanupResult:
        if self.cleanup is None:
            raise AssertionError("cleanup was not requested")
        request, callback = self.cleanup
        result = _CleanupResult(request.monitor_generation, request.session_generation, outcome)
        callback(result)  # type: ignore[operator]
        return result


class Sink:
    def __init__(self) -> None:
        self.items: list[tuple[TargetLockMonitorStatus, TargetLockFact | None]] = []
        self.raise_on_call: int | None = None

    def __call__(self, status: TargetLockMonitorStatus, fact: TargetLockFact | None) -> None:
        self.items.append((status, fact))
        if self.raise_on_call == len(self.items):
            raise RuntimeError("private sink failure")


def policy(**changes: object) -> _TargetLockMonitorPolicy:
    values = {
        "initial_delay_ns": 10,
        "observation_interval_ns": 20,
        "maximum_fact_age_ns": 30,
        "maximum_transaction_duration_ns": 40,
        "maximum_scheduler_lateness_ns": 5,
        "maximum_tick_count": 5,
    }
    values.update(changes)
    return _TargetLockMonitorPolicy(**values)  # type: ignore[arg-type]


class Bundle:
    def __init__(self, *, monitor_policy: object | None = None, worker: FakeWorker | None = None, sink: Sink | None = None, worker_factory: object | None = None, retain_status_history: bool = True) -> None:
        self.clock = FakeClock()
        self.scheduler = FakeScheduler()
        self.worker = worker or FakeWorker()
        self.sink = sink or Sink()
        self.coordinator = TargetLockMonitorCoordinator(
            policy=monitor_policy if monitor_policy is not None else policy(),
            clock=self.clock,
            scheduler=self.scheduler,
            worker_factory=worker_factory or (lambda: self.worker),  # type: ignore[arg-type]
            sink=self.sink,
            retain_status_history=retain_status_history,
        )

    def request_start(self) -> None:
        if not self.coordinator.start(session_generation=7):
            raise AssertionError("startup request was not accepted")

    def accept_start(self) -> None:
        self.request_start()
        self.worker.deliver_start()

    def begin_tick(self, now_ns: int | None = None) -> _TransactionRequest:
        entry = self.scheduler.active[-1]
        self.clock.now_ns = entry[1].due_at_ns if now_ns is None else now_ns
        self.scheduler.fire(entry)
        if self.worker.transaction is None:
            raise AssertionError("transaction was not submitted")
        return self.worker.transaction[0]


class PolicyAndRecordTests(unittest.TestCase):
    def test_current_only_retention_replaces_internal_status_history(self) -> None:
        bundle = Bundle(retain_status_history=False)
        bundle.accept_start()
        self.assertEqual(len(bundle.coordinator.status_history), 1)
        self.assertIs(
            bundle.coordinator.status_history[0],
            bundle.coordinator.status,
        )

    def test_public_models_remain_frozen_strict_and_sanitized(self) -> None:
        status = TargetLockMonitorStatus(
            TargetLockMonitorState.WAITING,
            TargetLockMonitorReason.TARGET_PRESENT,
            TargetLockFactState.PRESENT,
            False,
        )
        with self.assertRaises(FrozenInstanceError):
            status.reason = TargetLockMonitorReason.WAITING  # type: ignore[misc]
        self.assertEqual(
            {item.name for item in fields(TargetLockMonitorStatus)},
            {"state", "reason", "fact_state", "cleanup_pending"},
        )
        forbidden = {
            "timestamp", "generation", "duration", "count", "pid", "hwnd",
            "path", "digest", "handle", "address", "pointer", "bytes",
            "error", "exception", "identity", "history",
        }
        self.assertTrue(forbidden.isdisjoint({item.name for item in fields(status)}))
        with self.assertRaises(TypeError):
            TargetLockMonitorStatus("Waiting", status.reason, None, False)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            TargetLockMonitorStatus(status.state, status.reason, None, 1)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            TargetLockMonitorStatus(
                TargetLockMonitorState.WAITING,
                TargetLockMonitorReason.TARGET_PRESENT,
                None,
                False,
            )

    def test_policy_has_no_defaults_and_rejects_boolean_overflow_and_nonpositive_values(self) -> None:
        signature = inspect.signature(_TargetLockMonitorPolicy)
        self.assertTrue(all(item.default is inspect.Parameter.empty for item in signature.parameters.values()))
        for name in signature.parameters:
            for value in (0, -1, True, 1.5, "1", MAX_SAFE + 1):
                with self.subTest(name=name, value=value):
                    with self.assertRaises((TypeError, ValueError)):
                        policy(**{name: value})

    def test_approved_p6_policy_is_exact_immutable_and_resource_bounded(self) -> None:
        approved = APPROVED_TARGET_LOCK_MONITOR_POLICY
        self.assertEqual(
            {
                item.name: getattr(approved, item.name)
                for item in fields(approved)
            },
            {
                "initial_delay_ns": 100_000_000,
                "observation_interval_ns": 100_000_000,
                "maximum_fact_age_ns": 250_000_000,
                "maximum_transaction_duration_ns": 250_000_000,
                "maximum_scheduler_lateness_ns": 100_000_000,
                "maximum_tick_count": 216_000,
            },
        )
        self.assertEqual(approved.maximum_tick_count * 27, 5_832_000)
        with self.assertRaises(FrozenInstanceError):
            approved.observation_interval_ns = 1  # type: ignore[misc]

    def test_private_crossing_records_are_frozen_and_sanitized(self) -> None:
        startup = _StartupRequest(1, 2)
        with self.assertRaises(FrozenInstanceError):
            startup.monitor_generation = 3  # type: ignore[misc]
        self.assertEqual({item.name for item in fields(_StartupResult)}, {"monitor_generation", "session_generation", "reason"})
        self.assertEqual({item.name for item in fields(_TransactionResult)}, {"monitor_generation", "session_generation", "transaction_generation", "completed_at_ns", "reason", "fact_state"})
        self.assertEqual({item.name for item in fields(_CleanupResult)}, {"monitor_generation", "session_generation", "outcome"})
        text = repr(_TransactionResult(1, 2, 3, 4, TargetLockMonitorReason.TARGET_ABSENT, TargetLockFactState.ABSENT)).lower()
        for forbidden in ("pid", "path", "digest", "handle", "address", "pointer", "bytes", "exception"):
            self.assertNotIn(forbidden, text)
        for constructor in (
            lambda: _StartupRequest(True, 2),
            lambda: _TransactionRequest(1, True, 3, 4),
            lambda: _TransactionRequest(1, 2, 3, MAX_SAFE + 1),
            lambda: _CleanupRequest(1, -1),
        ):
            with self.assertRaises((TypeError, ValueError)):
                constructor()


class AsyncStartupTests(unittest.TestCase):
    def test_start_is_asynchronous_and_schedules_only_after_success(self) -> None:
        bundle = Bundle()
        self.assertEqual(
            bundle.coordinator.status,
            TargetLockMonitorStatus(
                TargetLockMonitorState.NOT_REQUESTED,
                TargetLockMonitorReason.NOT_REQUESTED,
                None,
                False,
            ),
        )
        bundle.request_start()
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.VALIDATING)
        self.assertEqual(bundle.scheduler.entries, [])
        self.assertEqual(bundle.worker.submit_calls, 0)
        bundle.worker.deliver_start()
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.WAITING)
        self.assertEqual(len(bundle.scheduler.active), 1)
        self.assertEqual(bundle.scheduler.active[0][0], 10)
        self.assertEqual(
            [status.state for status in bundle.coordinator.status_history],
            [
                TargetLockMonitorState.NOT_REQUESTED,
                TargetLockMonitorState.VALIDATING,
                TargetLockMonitorState.WAITING,
            ],
        )

    def test_startup_refusal_error_unsupported_and_process_exit_are_terminal(self) -> None:
        for reason in (
            TargetLockMonitorReason.VALIDATION_REFUSED,
            TargetLockMonitorReason.VALIDATION_ERROR,
            TargetLockMonitorReason.UNSUPPORTED_PLATFORM,
            TargetLockMonitorReason.PROCESS_EXIT,
            TargetLockMonitorReason.WORKER_CREATION_FAILED,
            TargetLockMonitorReason.WORKER_ERROR,
            TargetLockMonitorReason.DELIVERY_ERROR,
            TargetLockMonitorReason.CLEANUP_ERROR,
        ):
            with self.subTest(reason=reason):
                bundle = Bundle()
                bundle.request_start()
                bundle.worker.deliver_start(reason)
                self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
                self.assertIs(bundle.coordinator.status.reason, reason)
                self.assertEqual(bundle.scheduler.entries, [])

    def test_stop_during_validation_revokes_authority_and_late_success_is_inert(self) -> None:
        worker = FakeWorker()
        worker.inline_cleanup = False
        bundle = Bundle(worker=worker)
        bundle.request_start()
        request, callback = worker.startup  # type: ignore[misc]
        self.assertTrue(bundle.coordinator.stop(TargetLockMonitorReason.USER_STOP))
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPING)
        callback(_StartupResult(request.monitor_generation, request.session_generation, TargetLockMonitorReason.WAITING))  # type: ignore[operator]
        self.assertEqual(bundle.scheduler.entries, [])
        worker.deliver_cleanup()
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.USER_STOP)

    def test_stale_duplicate_and_malformed_startup_callbacks_are_suppressed_or_terminal(self) -> None:
        stale = Bundle()
        stale.request_start()
        request, callback = stale.worker.startup  # type: ignore[misc]
        for result in (
            _StartupResult(request.monitor_generation + 1, request.session_generation, TargetLockMonitorReason.WAITING),
            _StartupResult(request.monitor_generation, request.session_generation + 1, TargetLockMonitorReason.WAITING),
        ):
            callback(result)  # type: ignore[operator]
            self.assertIs(stale.coordinator.status.state, TargetLockMonitorState.VALIDATING)
        stale.worker.deliver_start()
        history_size = len(stale.coordinator.status_history)
        stale.worker.deliver_start()
        self.assertEqual(len(stale.coordinator.status_history), history_size)

        malformed = Bundle()
        malformed.request_start()
        malformed.worker.startup[1](object())  # type: ignore[index,operator]
        self.assertIs(malformed.coordinator.status.reason, TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT)

    def test_inline_startup_delivery_is_rejected(self) -> None:
        worker = FakeWorker()
        worker.inline_startup = _StartupResult(1, 7, TargetLockMonitorReason.WAITING)
        bundle = Bundle(worker=worker)
        self.assertFalse(bundle.coordinator.start(session_generation=7))
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.DELIVERY_ERROR)
        self.assertEqual(bundle.scheduler.entries, [])

    def test_worker_factory_and_submission_errors_map_without_reads_or_scheduling(self) -> None:
        def explode() -> object:
            raise RuntimeError("private factory")

        bundle = Bundle(worker_factory=explode)
        self.assertFalse(bundle.coordinator.start(session_generation=1))
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.WORKER_CREATION_FAILED)

        worker = FakeWorker()
        worker.start_result = False
        rejected = Bundle(worker=worker)
        self.assertFalse(rejected.coordinator.start(session_generation=1))
        self.assertIs(rejected.coordinator.status.reason, TargetLockMonitorReason.WORKER_CREATION_FAILED)

        raised_worker = FakeWorker()
        raised_worker.start_error = RuntimeError("private startup failure")
        raised = Bundle(worker=raised_worker)
        self.assertFalse(raised.coordinator.start(session_generation=1))
        self.assertIs(
            raised.coordinator.status.reason,
            TargetLockMonitorReason.WORKER_CREATION_FAILED,
        )
        self.assertEqual(raised.scheduler.entries, [])

    def test_duplicate_start_is_inert_and_invalid_policy_fails_before_worker(self) -> None:
        bundle = Bundle()
        bundle.request_start()
        history = bundle.coordinator.status_history
        self.assertFalse(bundle.coordinator.start(session_generation=8))
        self.assertEqual(bundle.coordinator.status_history, history)
        self.assertEqual(bundle.worker.start_calls, 1)

        invalid = Bundle(monitor_policy=object())
        self.assertFalse(invalid.coordinator.start(session_generation=1))
        self.assertIs(invalid.coordinator.status.reason, TargetLockMonitorReason.INVALID_POLICY)
        self.assertEqual(invalid.worker.start_calls, 0)

    def test_reentrant_sink_start_is_inert_during_validating_and_waiting(self) -> None:
        bundle = Bundle()
        outcomes: list[bool] = []

        def sink(status: TargetLockMonitorStatus, fact: TargetLockFact | None) -> None:
            bundle.sink.items.append((status, fact))
            outcomes.append(bundle.coordinator.start(session_generation=99))

        bundle.coordinator._sink = sink
        bundle.request_start()
        bundle.worker.deliver_start()
        self.assertEqual(outcomes, [False, False])
        self.assertEqual(len(bundle.scheduler.active), 1)
        self.assertEqual(bundle.worker.start_calls, 1)

    def test_reentrant_worker_factory_and_start_cannot_resurrect_after_stop(self) -> None:
        factory_bundle = Bundle()

        def stopping_factory() -> FakeWorker:
            self.assertTrue(factory_bundle.coordinator.stop(
                TargetLockMonitorReason.EMERGENCY_STOP
            ))
            return factory_bundle.worker

        factory_bundle.coordinator._worker_factory = stopping_factory
        self.assertFalse(factory_bundle.coordinator.start(session_generation=7))
        self.assertEqual(factory_bundle.worker.start_calls, 0)
        self.assertEqual(factory_bundle.scheduler.entries, [])
        self.assertIs(
            factory_bundle.coordinator.status.reason,
            TargetLockMonitorReason.EMERGENCY_STOP,
        )

        start_bundle = Bundle()

        def stopping_start(request: _StartupRequest, callback: object) -> bool:
            start_bundle.worker.start_calls += 1
            self.assertTrue(start_bundle.coordinator.stop(TargetLockMonitorReason.USER_STOP))
            return True

        start_bundle.worker.start = stopping_start  # type: ignore[method-assign]
        self.assertFalse(start_bundle.coordinator.start(session_generation=7))
        self.assertEqual(start_bundle.worker.start_calls, 1)
        self.assertEqual(start_bundle.scheduler.entries, [])
        self.assertIs(start_bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
        self.assertIs(start_bundle.coordinator.status.reason, TargetLockMonitorReason.USER_STOP)


class SchedulingAndTransactionTests(unittest.TestCase):
    def test_successful_result_publishes_fact_and_next_ordinary_token(self) -> None:
        bundle = Bundle()
        bundle.accept_start()
        request = bundle.begin_tick()
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.READING)
        self.assertEqual(len(bundle.scheduler.entries), 1)
        bundle.worker.deliver_transaction(completed_at_ns=request.started_at_ns + 1)
        bundle.clock.now_ns = request.started_at_ns + 1
        fact = bundle.coordinator.current_fact()
        self.assertIs(type(fact), TargetLockFact)
        self.assertIs(fact.state, TargetLockFactState.PRESENT)
        self.assertEqual(
            fact.foreground_checked_not_before_ns,
            request.started_at_ns,
        )
        self.assertEqual(bundle.scheduler.entries[-1][0], 20)

        bundle.begin_tick()
        self.assertIsNone(bundle.coordinator.current_fact())
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.READING)

    def test_absent_changed_unavailable_and_foreground_transients_preserve_interval(self) -> None:
        cases = (
            (TargetLockMonitorReason.TARGET_ABSENT, TargetLockFactState.ABSENT),
            (TargetLockMonitorReason.EVIDENCE_CHANGED, None),
            (TargetLockMonitorReason.OBSERVATION_UNAVAILABLE, None),
            (TargetLockMonitorReason.FOREGROUND_MISMATCH, None),
            (TargetLockMonitorReason.FOREGROUND_UNAVAILABLE, None),
        )
        for reason, state in cases:
            with self.subTest(reason=reason):
                bundle = Bundle()
                bundle.accept_start()
                bundle.begin_tick()
                bundle.worker.deliver_transaction(reason, state)
                self.assertIs(bundle.coordinator.status.reason, reason)
                self.assertEqual(bundle.scheduler.entries[-1][0], 20)

    def test_terminal_transaction_reason_coverage(self) -> None:
        terminal = (
            TargetLockMonitorReason.IDENTITY_CHANGED,
            TargetLockMonitorReason.IDENTITY_REFUSED,
            TargetLockMonitorReason.READ_PATH_REFUSED,
            TargetLockMonitorReason.OBSERVATION_REFUSED,
            TargetLockMonitorReason.UNSUPPORTED_PLATFORM,
            TargetLockMonitorReason.IDENTITY_ERROR,
            TargetLockMonitorReason.FOREGROUND_ERROR,
            TargetLockMonitorReason.READ_PATH_ERROR,
            TargetLockMonitorReason.OBSERVATION_ERROR,
            TargetLockMonitorReason.CLOCK_ERROR,
            TargetLockMonitorReason.PROCESS_EXIT,
            TargetLockMonitorReason.WORKER_ERROR,
            TargetLockMonitorReason.DELIVERY_ERROR,
            TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT,
        )
        for reason in terminal:
            with self.subTest(reason=reason):
                bundle = Bundle()
                bundle.accept_start()
                bundle.begin_tick()
                bundle.worker.deliver_transaction(reason, None)
                self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
                self.assertIs(bundle.coordinator.status.reason, reason)

    def test_early_tick_rearms_same_token_and_other_invalid_deliveries_are_inert(self) -> None:
        bundle = Bundle()
        bundle.accept_start()
        entry = bundle.scheduler.active[-1]
        bundle.clock.now_ns = entry[1].due_at_ns - 1
        bundle.scheduler.fire(entry)
        self.assertIsNone(bundle.worker.transaction)
        self.assertEqual(len(bundle.scheduler.entries), 2)
        rearmed = bundle.scheduler.entries[-1]
        self.assertEqual(rearmed[0], 1)
        self.assertEqual(rearmed[1], entry[1])
        bundle.clock.now_ns = entry[1].due_at_ns
        for change in (
            {"monitor_generation": entry[1].monitor_generation + 1},
            {"session_generation": entry[1].session_generation + 1},
            {"schedule_generation": entry[1].schedule_generation + 1},
        ):
            entry[2](replace(entry[1], **change))  # type: ignore[operator]
            self.assertIsNone(bundle.worker.transaction)

        wrong_context = Thread(target=lambda: entry[2](entry[1]))  # type: ignore[operator]
        wrong_context.start()
        wrong_context.join(timeout=2)
        self.assertFalse(wrong_context.is_alive())
        self.assertIsNone(bundle.worker.transaction)

        bundle.scheduler.fire(rearmed)
        request, callback = bundle.worker.transaction  # type: ignore[misc]
        bundle.scheduler.fire(rearmed)
        self.assertEqual(bundle.worker.submit_calls, 1)
        stale = _TransactionResult(
            request.monitor_generation + 1,
            request.session_generation,
            request.transaction_generation,
            request.started_at_ns,
            TargetLockMonitorReason.TARGET_PRESENT,
            TargetLockFactState.PRESENT,
        )
        callback(stale)  # type: ignore[operator]
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.READING)

    def test_lateness_duration_fact_age_and_session_limit_boundaries(self) -> None:
        late = Bundle()
        late.accept_start()
        entry = late.scheduler.active[-1]
        late.clock.now_ns = entry[1].due_at_ns + 6
        late.scheduler.fire(entry)
        self.assertEqual(late.worker.submit_calls, 0)
        self.assertIs(late.coordinator.status.reason, TargetLockMonitorReason.TICK_LATE)

        expired = Bundle()
        expired.accept_start()
        request = expired.begin_tick()
        expired.worker.deliver_transaction(completed_at_ns=request.started_at_ns + 41)
        self.assertIs(expired.coordinator.status.reason, TargetLockMonitorReason.TRANSACTION_EXPIRED)

        fact_age = Bundle()
        fact_age.accept_start()
        request = fact_age.begin_tick()
        fact_age.worker.deliver_transaction(completed_at_ns=request.started_at_ns)
        fact_age.clock.now_ns = request.started_at_ns + 31
        self.assertIsNone(fact_age.coordinator.current_fact())
        self.assertIs(fact_age.coordinator.status.reason, TargetLockMonitorReason.FACT_EXPIRED)

        limited = Bundle(monitor_policy=policy(maximum_tick_count=1))
        limited.accept_start()
        limited.begin_tick()
        limited.worker.deliver_transaction()
        self.assertIs(limited.coordinator.status.reason, TargetLockMonitorReason.SESSION_LIMIT_REACHED)

    def test_scheduler_submit_inline_and_clock_failures_fail_closed(self) -> None:
        inline_schedule = Bundle()

        def deliver_inline(delay_ns: int, token: _ScheduledTickToken, callback: object) -> bool:
            inline_schedule.clock.now_ns = token.due_at_ns
            callback(token)  # type: ignore[operator]
            return True

        inline_schedule.scheduler.schedule = deliver_inline  # type: ignore[method-assign]
        inline_schedule.request_start()
        inline_schedule.worker.deliver_start()
        self.assertIs(
            inline_schedule.coordinator.status.reason,
            TargetLockMonitorReason.SCHEDULER_ERROR,
        )
        self.assertEqual(inline_schedule.worker.submit_calls, 0)

        schedule = Bundle()
        schedule.scheduler.accept = False
        schedule.request_start()
        schedule.worker.deliver_start()
        self.assertIs(schedule.coordinator.status.reason, TargetLockMonitorReason.SCHEDULER_ERROR)

        schedule_exception = Bundle()
        schedule_exception.scheduler.error = RuntimeError("private scheduler failure")
        schedule_exception.request_start()
        schedule_exception.worker.deliver_start()
        self.assertIs(
            schedule_exception.coordinator.status.reason,
            TargetLockMonitorReason.SCHEDULER_ERROR,
        )

        early_rearm = Bundle()
        early_rearm.accept_start()
        early_entry = early_rearm.scheduler.active[-1]
        early_rearm.clock.now_ns = early_entry[1].due_at_ns - 1
        early_rearm.scheduler.accept = False
        early_rearm.scheduler.fire(early_entry)
        self.assertIs(
            early_rearm.coordinator.status.reason,
            TargetLockMonitorReason.SCHEDULER_ERROR,
        )
        self.assertEqual(early_rearm.worker.submit_calls, 0)

        submit = Bundle()
        submit.accept_start()
        submit.worker.submit_result = False
        entry = submit.scheduler.active[-1]
        submit.clock.now_ns = entry[1].due_at_ns
        submit.scheduler.fire(entry)
        self.assertIs(submit.coordinator.status.reason, TargetLockMonitorReason.WORKER_ERROR)

        submit_exception = Bundle()
        submit_exception.accept_start()
        submit_exception.worker.submit_error = RuntimeError("private submit failure")
        entry = submit_exception.scheduler.active[-1]
        submit_exception.clock.now_ns = entry[1].due_at_ns
        submit_exception.scheduler.fire(entry)
        self.assertIs(
            submit_exception.coordinator.status.reason,
            TargetLockMonitorReason.WORKER_ERROR,
        )

        inline = Bundle()
        inline.accept_start()
        request_token = inline.scheduler.active[-1]
        inline.worker.inline_transaction = _TransactionResult(
            request_token[1].monitor_generation,
            request_token[1].session_generation,
            1,
            request_token[1].due_at_ns,
            TargetLockMonitorReason.TARGET_PRESENT,
            TargetLockFactState.PRESENT,
        )
        inline.clock.now_ns = request_token[1].due_at_ns
        inline.scheduler.fire(request_token)
        self.assertIs(inline.coordinator.status.reason, TargetLockMonitorReason.DELIVERY_ERROR)

        clock = Bundle()
        clock.request_start()
        clock.clock.error = RuntimeError("private clock")
        clock.worker.deliver_start()
        self.assertIs(clock.coordinator.status.reason, TargetLockMonitorReason.CLOCK_ERROR)

    def test_exact_lateness_duration_and_fact_age_boundaries_are_accepted(self) -> None:
        lateness = Bundle()
        lateness.accept_start()
        token = lateness.scheduler.active[-1][1]
        request = lateness.begin_tick(token.due_at_ns + 5)
        lateness.worker.deliver_transaction(completed_at_ns=request.started_at_ns)
        self.assertIs(lateness.coordinator.status.reason, TargetLockMonitorReason.TARGET_PRESENT)

        duration = Bundle()
        duration.accept_start()
        request = duration.begin_tick()
        duration.worker.deliver_transaction(completed_at_ns=request.started_at_ns + 40)
        duration.clock.now_ns = request.started_at_ns + 40
        self.assertIsNotNone(duration.coordinator.current_fact())

        age = Bundle()
        age.accept_start()
        request = age.begin_tick()
        age.worker.deliver_transaction(completed_at_ns=request.started_at_ns)
        age.clock.now_ns = request.started_at_ns + 30
        self.assertIsNotNone(age.coordinator.current_fact())

    def test_deadline_overflow_negative_and_rewinding_clocks_fail_closed(self) -> None:
        overflow = Bundle()
        overflow.clock.now_ns = MAX_SAFE - 5
        overflow.request_start()
        overflow.worker.deliver_start()
        self.assertIs(overflow.coordinator.status.reason, TargetLockMonitorReason.SCHEDULER_ERROR)

        negative = Bundle()
        negative.clock.now_ns = -1
        negative.request_start()
        negative.worker.deliver_start()
        self.assertIs(negative.coordinator.status.reason, TargetLockMonitorReason.CLOCK_ERROR)

        rewind = Bundle()
        rewind.accept_start()
        request = rewind.begin_tick()
        rewind.worker.deliver_transaction(completed_at_ns=request.started_at_ns)
        rewind.clock.now_ns = request.started_at_ns - 1
        self.assertIsNone(rewind.coordinator.current_fact())
        self.assertIs(rewind.coordinator.status.reason, TargetLockMonitorReason.CLOCK_ERROR)

        ordinary_overflow = Bundle(
            monitor_policy=policy(maximum_transaction_duration_ns=MAX_SAFE)
        )
        ordinary_overflow.accept_start()
        request = ordinary_overflow.begin_tick()
        ordinary_overflow.worker.deliver_transaction(
            completed_at_ns=MAX_SAFE - 10
        )
        self.assertIs(
            ordinary_overflow.coordinator.status.reason,
            TargetLockMonitorReason.SCHEDULER_ERROR,
        )

    def test_generation_and_tick_counter_overflow_fail_closed(self) -> None:
        for session_generation in (True, -1, MAX_SAFE + 1):
            with self.subTest(session_generation=session_generation):
                bundle = Bundle()
                self.assertFalse(bundle.coordinator.start(session_generation=session_generation))  # type: ignore[arg-type]
                self.assertIs(
                    bundle.coordinator.status.reason,
                    TargetLockMonitorReason.INVALID_POLICY,
                )
                self.assertEqual(bundle.worker.start_calls, 0)

        monitor = Bundle()
        monitor.coordinator._monitor_generation = MAX_SAFE
        self.assertFalse(monitor.coordinator.start(session_generation=1))
        self.assertIs(monitor.coordinator.status.reason, TargetLockMonitorReason.INVALID_POLICY)

        schedule = Bundle()
        schedule.coordinator._schedule_generation = MAX_SAFE
        schedule.request_start()
        schedule.worker.deliver_start()
        self.assertIs(schedule.coordinator.status.reason, TargetLockMonitorReason.SCHEDULER_ERROR)

        transaction = Bundle()
        transaction.accept_start()
        transaction.coordinator._transaction_generation = MAX_SAFE
        entry = transaction.scheduler.active[-1]
        transaction.clock.now_ns = entry[1].due_at_ns
        transaction.scheduler.fire(entry)
        self.assertIs(transaction.coordinator.status.reason, TargetLockMonitorReason.INVALID_POLICY)

        tick = Bundle()
        tick.accept_start()
        tick.coordinator._tick_count = MAX_SAFE
        entry = tick.scheduler.active[-1]
        tick.clock.now_ns = entry[1].due_at_ns
        tick.scheduler.fire(entry)
        self.assertIs(tick.coordinator.status.reason, TargetLockMonitorReason.INVALID_POLICY)

    def test_boolean_token_malformed_result_and_all_generation_mismatches(self) -> None:
        token_bundle = Bundle()
        token_bundle.accept_start()
        entry = token_bundle.scheduler.active[-1]
        entry[2](replace(entry[1], monitor_generation=True))  # type: ignore[operator]
        self.assertEqual(token_bundle.worker.submit_calls, 0)

        for field_name in ("monitor_generation", "session_generation", "transaction_generation"):
            with self.subTest(field=field_name):
                bundle = Bundle()
                bundle.accept_start()
                request = bundle.begin_tick()
                callback = bundle.worker.transaction[1]  # type: ignore[index]
                values = {
                    "monitor_generation": request.monitor_generation,
                    "session_generation": request.session_generation,
                    "transaction_generation": request.transaction_generation,
                }
                values[field_name] += 1
                callback(_TransactionResult(
                    values["monitor_generation"],
                    values["session_generation"],
                    values["transaction_generation"],
                    request.started_at_ns,
                    TargetLockMonitorReason.TARGET_PRESENT,
                    TargetLockFactState.PRESENT,
                ))  # type: ignore[operator]
                self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.READING)

        malformed = Bundle()
        malformed.accept_start()
        malformed.begin_tick()
        malformed.worker.transaction[1](object())  # type: ignore[index,operator]
        self.assertIs(malformed.coordinator.status.reason, TargetLockMonitorReason.MALFORMED_DEPENDENCY_RESULT)


class StopCleanupAndIsolationTests(unittest.TestCase):
    def test_stop_before_start_is_terminal_and_cannot_restart(self) -> None:
        bundle = Bundle()
        self.assertTrue(bundle.coordinator.stop(TargetLockMonitorReason.USER_STOP))
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.USER_STOP)
        self.assertFalse(bundle.coordinator.start(session_generation=7))
        self.assertEqual(bundle.worker.start_calls, 0)

    def test_cleanup_delivery_orders_stopping_then_immutable_stopped(self) -> None:
        worker = FakeWorker()
        worker.inline_cleanup = False
        bundle = Bundle(worker=worker)
        bundle.accept_start()
        self.assertTrue(bundle.coordinator.stop(TargetLockMonitorReason.EMERGENCY_STOP))
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPING)
        self.assertTrue(bundle.coordinator.status.cleanup_pending)
        worker.deliver_cleanup()
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
        self.assertFalse(bundle.coordinator.status.cleanup_pending)
        history = bundle.coordinator.status_history
        self.assertTrue(bundle.coordinator.stop(TargetLockMonitorReason.QUIT))
        self.assertFalse(bundle.coordinator.start(session_generation=9))
        self.assertEqual(bundle.coordinator.status_history, history)

    def test_stop_while_waiting_cancels_exact_token_and_cleanup_is_once(self) -> None:
        worker = FakeWorker()
        worker.inline_cleanup = False
        bundle = Bundle(worker=worker)
        bundle.accept_start()
        token = bundle.scheduler.active[-1][1]
        self.assertTrue(bundle.coordinator.stop(TargetLockMonitorReason.USER_STOP))
        self.assertEqual(bundle.scheduler.cancelled, [token])
        self.assertEqual(worker.stop_calls, 1)
        self.assertTrue(bundle.coordinator.status.cleanup_pending)
        worker.deliver_cleanup()
        self.assertTrue(bundle.coordinator.stop(TargetLockMonitorReason.QUIT))
        self.assertEqual(worker.stop_calls, 1)

    def test_start_while_cleanup_pending_is_inert_and_original_stop_wins(self) -> None:
        worker = FakeWorker()
        worker.inline_cleanup = False
        bundle = Bundle(worker=worker)
        bundle.accept_start()
        bundle.coordinator.stop(TargetLockMonitorReason.WINDOW_CLOSE)
        status = bundle.coordinator.status
        history = bundle.coordinator.status_history
        self.assertFalse(bundle.coordinator.start(session_generation=9))
        self.assertEqual(bundle.coordinator.status, status)
        self.assertEqual(bundle.coordinator.status_history, history)
        worker.deliver_cleanup()
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.WINDOW_CLOSE)

    def test_stale_duplicate_malformed_and_failed_cleanup(self) -> None:
        worker = FakeWorker()
        worker.inline_cleanup = False
        bundle = Bundle(worker=worker)
        bundle.accept_start()
        bundle.coordinator.stop(TargetLockMonitorReason.USER_STOP)
        request, callback = worker.cleanup  # type: ignore[misc]
        for result in (
            _CleanupResult(request.monitor_generation + 1, request.session_generation, _CleanupOutcome.COMPLETED),
            _CleanupResult(request.monitor_generation, request.session_generation + 1, _CleanupOutcome.COMPLETED),
        ):
            callback(result)  # type: ignore[operator]
            self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPING)
        callback(object())  # type: ignore[operator]
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.CLEANUP_ERROR)
        history = bundle.coordinator.status_history
        callback(_CleanupResult(request.monitor_generation, request.session_generation, _CleanupOutcome.COMPLETED))  # type: ignore[operator]
        self.assertEqual(bundle.coordinator.status_history, history)

        failed_worker = FakeWorker()
        failed_worker.inline_cleanup = False
        failed = Bundle(worker=failed_worker)
        failed.accept_start()
        failed.coordinator.stop(TargetLockMonitorReason.SHUTDOWN)
        failed_worker.deliver_cleanup(_CleanupOutcome.ERROR)
        self.assertIs(failed.coordinator.status.reason, TargetLockMonitorReason.CLEANUP_ERROR)

    def test_wrong_context_cleanup_and_stop_delivery_failures_are_cleanup_error(self) -> None:
        worker = FakeWorker()
        worker.inline_cleanup = False
        bundle = Bundle(worker=worker)
        bundle.accept_start()
        bundle.coordinator.stop(TargetLockMonitorReason.USER_STOP)
        request, callback = worker.cleanup  # type: ignore[misc]
        thread = Thread(target=lambda: callback(_CleanupResult(
            request.monitor_generation,
            request.session_generation,
            _CleanupOutcome.COMPLETED,
        )))  # type: ignore[operator]
        thread.start()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.CLEANUP_ERROR)

        for mode in ("refused", "exception"):
            with self.subTest(mode=mode):
                failed_worker = FakeWorker()
                if mode == "refused":
                    failed_worker.stop_result = False
                else:
                    failed_worker.stop_error = RuntimeError("private cleanup delivery")
                failed = Bundle(worker=failed_worker)
                failed.accept_start()
                failed.coordinator.stop(TargetLockMonitorReason.SHUTDOWN)
                self.assertIs(
                    failed.coordinator.status.reason,
                    TargetLockMonitorReason.CLEANUP_ERROR,
                )

    def test_post_stop_result_and_tick_cannot_publish(self) -> None:
        worker = FakeWorker()
        worker.inline_cleanup = False
        bundle = Bundle(worker=worker)
        bundle.accept_start()
        entry = bundle.scheduler.active[-1]
        request = bundle.begin_tick()
        callback = worker.transaction[1]  # type: ignore[index]
        bundle.coordinator.stop(TargetLockMonitorReason.WINDOW_CLOSE)
        callback(_TransactionResult(
            request.monitor_generation,
            request.session_generation,
            request.transaction_generation,
            request.started_at_ns,
            TargetLockMonitorReason.TARGET_PRESENT,
            TargetLockFactState.PRESENT,
        ))  # type: ignore[operator]
        entry[2](entry[1])  # type: ignore[operator]
        self.assertIsNone(bundle.coordinator.current_fact())
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPING)

    def test_wrong_context_startup_callback_maps_delivery_error(self) -> None:
        worker = FakeWorker()
        worker.inline_cleanup = False
        bundle = Bundle(worker=worker)
        bundle.request_start()
        request, callback = worker.startup  # type: ignore[misc]
        thread = Thread(target=lambda: callback(_StartupResult(
            request.monitor_generation,
            request.session_generation,
            TargetLockMonitorReason.WAITING,
        )))  # type: ignore[operator]
        thread.start()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.DELIVERY_ERROR)

    def test_all_public_stop_reasons_and_scheduler_cancellation_error(self) -> None:
        for reason in (
            TargetLockMonitorReason.USER_STOP,
            TargetLockMonitorReason.EMERGENCY_STOP,
            TargetLockMonitorReason.QUIT,
            TargetLockMonitorReason.PROCESS_EXIT,
            TargetLockMonitorReason.WINDOW_CLOSE,
            TargetLockMonitorReason.SHUTDOWN,
            TargetLockMonitorReason.GENERATION_REPLACED,
        ):
            with self.subTest(reason=reason):
                bundle = Bundle()
                bundle.accept_start()
                self.assertTrue(bundle.coordinator.stop(reason))
                self.assertIs(bundle.coordinator.status.reason, reason)
                self.assertEqual(bundle.worker.stop_calls, 1)

        cancellation = Bundle()
        cancellation.accept_start()
        cancellation.scheduler.cancel_error = RuntimeError("private cancellation")
        cancellation.coordinator.stop(TargetLockMonitorReason.USER_STOP)
        self.assertIs(cancellation.coordinator.status.reason, TargetLockMonitorReason.SCHEDULER_ERROR)

    def test_reentrant_sink_stop_serializes_without_scheduling(self) -> None:
        bundle = Bundle()
        stopped = False

        def sink(status: TargetLockMonitorStatus, fact: TargetLockFact | None) -> None:
            nonlocal stopped
            bundle.sink.items.append((status, fact))
            if status.state is TargetLockMonitorState.WAITING and not stopped:
                stopped = True
                self.assertTrue(bundle.coordinator.stop(TargetLockMonitorReason.EMERGENCY_STOP))

        bundle.coordinator._sink = sink
        bundle.request_start()
        bundle.worker.deliver_start()
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.EMERGENCY_STOP)
        self.assertEqual(bundle.scheduler.entries, [])

    def test_stopping_sink_exception_becomes_final_delivery_error(self) -> None:
        sink = Sink()
        bundle = Bundle(sink=sink)
        bundle.accept_start()
        sink.raise_on_call = 3
        self.assertTrue(bundle.coordinator.stop(TargetLockMonitorReason.USER_STOP))
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.DELIVERY_ERROR)

    def test_sink_delivery_failure_is_sanitized_and_cleanup_still_finishes(self) -> None:
        sink = Sink()
        sink.raise_on_call = 2
        bundle = Bundle(sink=sink)
        bundle.request_start()
        bundle.worker.deliver_start()
        self.assertIs(bundle.coordinator.status.state, TargetLockMonitorState.STOPPED)
        self.assertIs(bundle.coordinator.status.reason, TargetLockMonitorReason.DELIVERY_ERROR)
        public = " ".join(
            f"{status.state.value} {status.reason.value}"
            for status, _ in sink.items
        )
        self.assertNotIn("private", public)

    def test_only_approved_modules_import_worker_and_only_explicit_adapters_construct_it(self) -> None:
        production = ROOT / "src" / "dragonsword_accessibility"
        worker_module = (
            "dragonsword_accessibility.services.target_lock_session_worker"
        )
        monitor_path = (
            "src/dragonsword_accessibility/services/target_lock_monitor.py"
        )
        timing_path = (
            "src/dragonsword_accessibility/services/"
            "target_lock_timing_measurement.py"
        )
        runtime_path = (
            "src/dragonsword_accessibility/services/"
            "target_lock_monitor_runtime.py"
        )
        approved_importers = {monitor_path, timing_path, runtime_path}
        b1_references: list[str] = []
        worker_imports: dict[str, list[ast.ImportFrom]] = {}
        worker_module_imports: list[str] = []
        worker_constructors: dict[str, int] = {}
        worker_name_uses: dict[str, int] = {}
        dynamic_resolution: list[str] = []

        for path in sorted(production.rglob("*.py")):
            relative = path.relative_to(ROOT).as_posix()
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            if relative != monitor_path and "TargetLockMonitorCoordinator" in source:
                b1_references.append(relative)

            direct_imports = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module == worker_module
            ]
            if direct_imports:
                worker_imports[relative] = direct_imports
            for node in ast.walk(tree):
                if isinstance(node, ast.Import) and any(
                    alias.name == worker_module for alias in node.names
                ):
                    worker_module_imports.append(relative)

            constructions = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "TargetLockSessionWorker"
                    or isinstance(node.func, ast.Attribute)
                    and node.func.attr == "TargetLockSessionWorker"
                )
            ]
            if constructions:
                worker_constructors[relative] = len(constructions)
            name_uses = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Name)
                and node.id == "TargetLockSessionWorker"
            ]
            if name_uses and path.name != "target_lock_session_worker.py":
                worker_name_uses[relative] = len(name_uses)

            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = [
                        alias.name
                        for alias in node.names
                    ]
                    module = node.module if isinstance(node, ast.ImportFrom) else None
                    if module == "importlib" or "importlib" in names:
                        dynamic_resolution.append(relative)
                if not isinstance(node, ast.Call):
                    continue
                function_name = node.func.id if isinstance(node.func, ast.Name) else ""
                attribute_name = (
                    node.func.attr if isinstance(node.func, ast.Attribute) else ""
                )
                if function_name in {
                    "__import__",
                    "import_module",
                    "exec",
                    "eval",
                    "globals",
                    "locals",
                    "vars",
                }:
                    dynamic_resolution.append(relative)
                if attribute_name == "import_module":
                    dynamic_resolution.append(relative)
                if function_name == "getattr" and len(node.args) >= 2:
                    expression = ast.get_source_segment(source, node.args[1]) or ""
                    normalized = "".join(
                        character
                        for character in expression
                        if character.isalnum() or character == "_"
                    ).casefold()
                    if "targetlocksessionworker" in normalized:
                        dynamic_resolution.append(relative)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.BinOp, ast.JoinedStr)):
                    continue
                expression = ast.get_source_segment(source, node) or ""
                normalized = "".join(
                    character
                    for character in expression
                    if character.isalnum() or character in "._"
                ).casefold()
                if (
                    "target_lock_session_worker" in normalized
                    or "targetlocksessionworker" in normalized
                ):
                    dynamic_resolution.append(relative)

        self.assertEqual(b1_references, [runtime_path])
        self.assertEqual(set(worker_imports), approved_importers)
        self.assertEqual(worker_module_imports, [])
        self.assertEqual(worker_constructors, {runtime_path: 1, timing_path: 1})
        self.assertEqual(worker_name_uses, {runtime_path: 1, timing_path: 1})
        self.assertEqual(dynamic_resolution, [])
        self.assertEqual(len(worker_imports[monitor_path]), 1)
        self.assertEqual(len(worker_imports[timing_path]), 1)
        self.assertEqual(len(worker_imports[runtime_path]), 1)
        timing_worker_aliases = [
            alias
            for node in worker_imports[timing_path]
            for alias in node.names
            if alias.name == "TargetLockSessionWorker"
        ]
        self.assertEqual(len(timing_worker_aliases), 1)
        self.assertIsNone(timing_worker_aliases[0].asname)
        runtime_worker_aliases = [
            alias
            for node in worker_imports[runtime_path]
            for alias in node.names
            if alias.name == "TargetLockSessionWorker"
        ]
        self.assertEqual(len(runtime_worker_aliases), 1)
        self.assertIsNone(runtime_worker_aliases[0].asname)
        self.assertFalse(
            any(
                alias.name == "TargetLockSessionWorker"
                for node in worker_imports[monitor_path]
                for alias in node.names
            )
        )

        app_path = production / "app.py"
        app_source = app_path.read_text(encoding="utf-8")
        app_tree = ast.parse(app_source)
        self.assertEqual(
            [
                node
                for node in app_tree.body
                if isinstance(node, ast.ImportFrom)
                and node.module
                == "dragonsword_accessibility.services.target_lock_timing_measurement"
            ],
            [],
        )
        timing_owner_calls = [
            node
            for node in ast.walk(app_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_TargetLockTimingApplicationResources"
        ]
        self.assertEqual(len(timing_owner_calls), 1)
        parents = {
            child: parent
            for parent in ast.walk(app_tree)
            for child in ast.iter_child_nodes(parent)
        }
        ancestors: list[ast.AST] = []
        current = parents.get(timing_owner_calls[0])
        while current is not None:
            ancestors.append(current)
            current = parents.get(current)
        self.assertTrue(
            any(
                isinstance(node, ast.If)
                and "measure_target_lock_timing_once"
                in (ast.get_source_segment(app_source, node.test) or "")
                for node in ancestors
            )
        )
        self.assertTrue(
            any(
                isinstance(node, ast.ClassDef) and node.name == "ApplicationShell"
                for node in ancestors
            )
        )

    def test_engine_snapshot_and_disabled_input_remain_unwired(self) -> None:
        models = (ROOT / "src" / "dragonsword_accessibility" / "models.py").read_text(encoding="utf-8")
        engine_snapshot = models.split("class EngineSnapshot:", 1)[1]
        self.assertNotIn("TargetLockMonitorStatus", engine_snapshot)
        input_source = (ROOT / "src" / "dragonsword_accessibility" / "services" / "input.py").read_text(encoding="utf-8")
        self.assertIn("class DisabledInputService", input_source)
        self.assertIn("return False", input_source)
        self.assertIn("return frozenset()", input_source)
        self.assertNotIn("target_lock_monitor", input_source)

    def test_monitor_has_no_native_qt_timing_or_operation_implementation(self) -> None:
        path = ROOT / "src" / "dragonsword_accessibility" / "services" / "target_lock_monitor.py"
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imports = {
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        self.assertFalse(any(name.startswith(("PySide6", "ctypes", "subprocess")) for name in imports))
        for forbidden in (
            "ReadProcessMemory", "sleep(", "Timer(", "CombatEngine",
            "ValidatedProcessMemoryReader", "get_ident", "_thread_ident",
        ):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
