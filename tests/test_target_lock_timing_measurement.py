from __future__ import annotations

import ast
from dataclasses import FrozenInstanceError, fields
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from unittest import TestCase, mock

from dragonsword_accessibility.app import (
    _LiveApplicationError,
    _TargetLockTimingApplicationResources,
    _default_target_lock_timing_factory,
    _live_intent,
    _validate_live_metadata,
    parse_args,
)
from dragonsword_accessibility.models import (
    ObservationLeaseState,
    TargetLockFactState,
    TargetLockMonitorReason,
)
from dragonsword_accessibility.services.observation_lease import (
    ObservationLeaseCoordinator,
    _AcquisitionOutcome,
    _AcquisitionResult,
    _ReleaseOutcome,
    _ReleaseResult,
)
from dragonsword_accessibility.services.target_lock_session_worker import (
    _CleanupOutcome,
    _CleanupResult,
    _StartupResult,
    _TransactionResult,
)
from dragonsword_accessibility.services.target_lock_timing_measurement import (
    TargetLockTimingMeasurement,
    _PendingTimingResult,
    _PreparedTargetState,
    _TargetLockTimingRecord,
    _TimingCleanupResult,
    _TimingDurations,
    _TimingFailure,
    _TimingLeaseRelease,
    _TimingTerminalNotification,
    _TimingTrace,
    _TimingTransactionOutcome,
    _TimingWorkerCleanup,
    parse_prepared_target_state,
)
from tests.test_observation_lease_wiring import live_args, metadata_patches
from tests.test_target_lock_session_worker import Harness, accepted_observation


ROOT = Path(__file__).resolve().parents[1]
MAX_SAFE = (1 << 63) - 1


class SequenceClock:
    def __init__(self, values: list[object]) -> None:
        self.values = list(values)
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        if not self.values:
            raise RuntimeError("synthetic clock exhausted")
        value = self.values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value  # type: ignore[return-value]


def durations(value: int = 1) -> _TimingDurations:
    return _TimingDurations(value * 8, *([value] * 8))


def pending_result() -> _PendingTimingResult:
    return _PendingTimingResult(
        _PreparedTargetState.PRESENT,
        _TimingTransactionOutcome.TARGET_PRESENT,
        durations(),
    )


def completed_record() -> _TargetLockTimingRecord:
    return _TargetLockTimingRecord.from_pending(
        pending_result(),
        _TimingWorkerCleanup.COMPLETED,
        _TimingLeaseRelease.RELEASED,
    )


class AdapterHarness:
    def __init__(
        self,
        *,
        prepared: _PreparedTargetState = _PreparedTargetState.PRESENT,
        present: bool = True,
        clock_values: list[object] | None = None,
    ) -> None:
        self.p4 = Harness()
        if not present:
            def absent_observation(*_args: object) -> object:
                self.p4.log.append("observation")
                self.p4.rpm_calls += 26
                return accepted_observation(False)

            self.p4.observation_callable = absent_observation
        self.clock = SequenceClock(
            list(range(100, 116)) if clock_values is None else clock_values
        )
        self.terminals: list[_TimingTerminalNotification] = []
        self.cleanups: list[_TimingCleanupResult] = []
        self.callback_failures = 0
        self.measurement = TargetLockTimingMeasurement(
            prepared_state=prepared,
            profile=self.p4.profile,
            thread_factory=self.p4.thread_factory,
            session_factory=self.p4._session_factory,
            identity_factory=lambda: self.p4.identity,
            foreground_factory=lambda: self.p4.foreground,
            read_path_factory=lambda: self.p4.read_path_callable,
            observation_factory=lambda: self.p4.observation_callable,
            monotonic_clock=self.clock,
            control_dispatcher=self.p4.dispatcher,
        )

    def start(self) -> bool:
        return self.measurement.start(
            self.terminals.append,
            self.cleanups.append,
            self._callback_failed,
        )

    def _callback_failed(self) -> None:
        self.callback_failures += 1

    def deliver_one(self) -> None:
        if not self.p4.dispatcher.wait_for_items():
            raise AssertionError("expected queued control delivery")
        self.p4.dispatcher.deliver_next()

    def deliver_until_terminal(self) -> _TimingTerminalNotification:
        for _ in range(4):
            if self.terminals:
                return self.terminals[0]
            self.deliver_one()
        raise AssertionError("terminal notification was not delivered")

    def authorize_and_finish(self) -> _TimingCleanupResult:
        if self.measurement.authorize_cleanup() is not True:
            raise AssertionError("cleanup authorization was refused")
        for _ in range(4):
            if self.cleanups:
                break
            self.deliver_one()
        if not self.cleanups:
            raise AssertionError("cleanup result was not delivered")
        for thread in self.p4.thread_factory.threads:
            thread.join(timeout=2)
            if thread.is_alive():
                raise AssertionError("worker did not terminate")
        return self.cleanups[0]


class RecordAndClockTests(TestCase):
    def test_private_record_is_frozen_exact_and_sanitized(self) -> None:
        record = completed_record()
        self.assertEqual(
            [field.name for field in fields(record)],
            [
                "prepared_state",
                "transaction_outcome",
                "full_transaction_ns",
                "request_to_first_operation_ns",
                "identity_precheck_ns",
                "foreground_precheck_ns",
                "read_path_ns",
                "target_observation_ns",
                "foreground_post_read_ns",
                "identity_revalidation_ns",
                "foreground_final_ns",
                "worker_cleanup",
                "lease_release",
            ],
        )
        with self.assertRaises(FrozenInstanceError):
            record.full_transaction_ns = 2  # type: ignore[misc]
        payload = record.to_json()
        self.assertEqual(set(json.loads(payload)), {field.name for field in fields(record)})
        for forbidden in (
            "executable",
            "digest",
            "pid",
            "sid",
            "handle",
            "address",
            "pointer",
            "thread",
            "timestamp",
            "target_identity",
        ):
            self.assertNotIn(forbidden, payload.casefold())

    def test_numeric_contract_rejects_boolean_negative_overflow_and_noninteger(self) -> None:
        for value in (True, -1, MAX_SAFE + 1, 1.0):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                _TimingDurations(value, *([0] * 8))  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            _TimingDurations(7, *([1] * 8))

    def test_private_records_reject_incoherent_outcome_cleanup_and_release(self) -> None:
        with self.assertRaises(ValueError):
            _PendingTimingResult(
                _PreparedTargetState.ABSENT,
                _TimingTransactionOutcome.TARGET_PRESENT,
                durations(),
            )
        valid = completed_record()
        common = (
            valid.prepared_state,
            valid.transaction_outcome,
            valid.full_transaction_ns,
            valid.request_to_first_operation_ns,
            valid.identity_precheck_ns,
            valid.foreground_precheck_ns,
            valid.read_path_ns,
            valid.target_observation_ns,
            valid.foreground_post_read_ns,
            valid.identity_revalidation_ns,
            valid.foreground_final_ns,
        )
        for cleanup, release in (
            (_TimingWorkerCleanup.ERROR, _TimingLeaseRelease.RELEASED),
            (_TimingWorkerCleanup.COMPLETED, _TimingLeaseRelease.ERROR),
        ):
            with self.subTest(cleanup=cleanup, release=release), self.assertRaises(
                ValueError
            ):
                _TargetLockTimingRecord(*common, cleanup, release)
        mismatched = (
            _PreparedTargetState.ABSENT,
            _TimingTransactionOutcome.TARGET_PRESENT,
            *common[2:],
            _TimingWorkerCleanup.COMPLETED,
            _TimingLeaseRelease.RELEASED,
        )
        with self.assertRaises(ValueError):
            _TargetLockTimingRecord(*mismatched)

    def test_prepared_state_is_explicit_and_has_no_default(self) -> None:
        self.assertIs(parse_prepared_target_state("absent"), _PreparedTargetState.ABSENT)
        self.assertIs(parse_prepared_target_state("present"), _PreparedTargetState.PRESENT)
        for value in (None, True, "Present", "", 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_prepared_target_state(value)

    def test_exact_nine_boundaries_and_full_transaction_excludes_cleanup(self) -> None:
        harness = AdapterHarness()
        self.assertTrue(harness.start())
        terminal = harness.deliver_until_terminal()
        self.assertIsNone(terminal.failure)
        self.assertEqual(harness.p4.backend.close_calls, 0)
        cleanup = harness.authorize_and_finish()
        self.assertIs(cleanup.worker_cleanup, _TimingWorkerCleanup.COMPLETED)
        pending = harness.measurement.take_pending_result()
        self.assertIsNotNone(pending)
        self.assertEqual(
            pending.durations,  # type: ignore[union-attr]
            _TimingDurations(15, 1, 1, 1, 1, 1, 1, 1, 1),
        )

    def test_clock_rewind_malformed_missing_duplicate_and_out_of_order_fail(self) -> None:
        for values in ([100, 99], [100, True], [100, -1], [100, MAX_SAFE + 1]):
            with self.subTest(values=values):
                harness = AdapterHarness(clock_values=list(values))
                self.assertTrue(harness.start())
                terminal = harness.deliver_until_terminal()
                self.assertIn(
                    terminal.failure,
                    {_TimingFailure.CLOCK_ERROR, _TimingFailure.TRANSACTION_FAILED},
                )
                harness.authorize_and_finish()
                self.assertIsNone(harness.measurement.take_pending_result())
        trace = _TimingTrace(SequenceClock([1, 2, 3]))
        trace.begin()
        with self.assertRaises(ValueError):
            trace.sample("foreground_precheck_before")
        trace.sample("identity_precheck_before")
        with self.assertRaises(ValueError):
            trace.sample("identity_precheck_before")
        with self.assertRaises(ValueError):
            trace.durations(2)


class HandshakeAndWorkerTests(TestCase):
    def test_transaction_terminal_waits_for_separate_cleanup_authorization(self) -> None:
        events: list[str] = []
        harness = AdapterHarness()
        harness.p4.backend.on_close = lambda: events.append("session close")
        self.assertTrue(harness.start())
        terminal = harness.deliver_until_terminal()
        events.append("transaction terminal")
        self.assertIsNone(terminal.failure)
        self.assertEqual(harness.p4.backend.close_calls, 0)
        events.append("P2 stop")
        self.assertTrue(harness.measurement.authorize_cleanup())
        events.append("P4 stop")
        for _ in range(4):
            if harness.cleanups:
                break
            harness.deliver_one()
        self.assertEqual(len(harness.cleanups), 1)
        self.assertLess(events.index("transaction terminal"), events.index("P2 stop"))
        self.assertLess(events.index("P2 stop"), events.index("P4 stop"))
        self.assertLess(events.index("P2 stop"), events.index("session close"))

    def test_present_and_absent_success_use_one_worker_one_transaction_and_27_calls(self) -> None:
        for prepared, present, outcome in (
            (
                _PreparedTargetState.PRESENT,
                True,
                _TimingTransactionOutcome.TARGET_PRESENT,
            ),
            (
                _PreparedTargetState.ABSENT,
                False,
                _TimingTransactionOutcome.TARGET_ABSENT,
            ),
        ):
            with self.subTest(prepared=prepared):
                harness = AdapterHarness(prepared=prepared, present=present)
                self.assertTrue(harness.start())
                self.assertIsNone(harness.deliver_until_terminal().failure)
                harness.authorize_and_finish()
                pending = harness.measurement.take_pending_result()
                self.assertIs(pending.transaction_outcome, outcome)  # type: ignore[union-attr]
                self.assertEqual(len(harness.p4.thread_factory.threads), 1)
                self.assertEqual(harness.p4.session_calls, 1)
                self.assertEqual(harness.p4.rpm_calls, 27)
                self.assertEqual(harness.p4.identity.calls, 2)
                self.assertEqual(harness.p4.foreground.calls, 3)
                self.assertEqual(harness.p4.backend.close_calls, 1)
                self.assertEqual(
                    [
                        item
                        for item in harness.p4.log
                        if item in {"identity", "foreground", "read_path", "observation"}
                    ],
                    [
                        "identity",
                        "foreground",
                        "read_path",
                        "observation",
                        "foreground",
                        "identity",
                        "foreground",
                    ],
                )

    def test_state_mismatch_and_transaction_error_are_categorical_and_not_repeated(self) -> None:
        mismatch = AdapterHarness(prepared=_PreparedTargetState.ABSENT, present=True)
        self.assertTrue(mismatch.start())
        self.assertIs(
            mismatch.deliver_until_terminal().failure,
            _TimingFailure.PREPARED_STATE_MISMATCH,
        )
        mismatch.authorize_and_finish()
        self.assertEqual(mismatch.p4.rpm_calls, 27)
        self.assertIsNone(mismatch.measurement.take_pending_result())

        failed = AdapterHarness()
        failed.p4.observation_callable = lambda *_args: (_ for _ in ()).throw(
            RuntimeError("private")
        )
        self.assertTrue(failed.start())
        self.assertIn(
            failed.deliver_until_terminal().failure,
            {_TimingFailure.TRANSACTION_FAILED, _TimingFailure.CLOCK_ERROR},
        )
        failed.authorize_and_finish()
        self.assertEqual(len(failed.p4.thread_factory.threads), 1)
        self.assertEqual(failed.p4.backend.close_calls, 1)

    def test_stop_during_running_revokes_before_cleanup_and_suppresses_result(self) -> None:
        harness = AdapterHarness()
        entered = Event()
        release = Event()
        original = harness.p4.observation_callable

        def blocked(*args: object) -> object:
            entered.set()
            release.wait(timeout=2)
            return original(*args)  # type: ignore[arg-type]

        harness.p4.observation_callable = blocked
        self.assertTrue(harness.start())
        harness.deliver_one()
        self.assertTrue(entered.wait(timeout=2))
        events = ["P2 stop"]
        self.assertTrue(harness.measurement.authorize_cleanup())
        events.append("P4 stop")
        release.set()
        for _ in range(4):
            if harness.cleanups:
                break
            harness.deliver_one()
        self.assertEqual(events, ["P2 stop", "P4 stop"])
        self.assertEqual(harness.terminals, [])
        self.assertEqual(len(harness.cleanups), 1)
        self.assertIs(harness.cleanups[0].failure, _TimingFailure.STOP_REQUESTED)
        self.assertIsNone(harness.measurement.take_pending_result())
        self.assertLessEqual(harness.p4.rpm_calls, 27)
        self.assertEqual(harness.p4.backend.close_calls, 1)

    def test_cleanup_uncertainty_discards_all_timing_state(self) -> None:
        harness = AdapterHarness()
        harness.p4.backend.close_error = RuntimeError("private")
        self.assertTrue(harness.start())
        self.assertIsNone(harness.deliver_until_terminal().failure)
        cleanup = harness.authorize_and_finish()
        self.assertIs(cleanup.worker_cleanup, _TimingWorkerCleanup.ERROR)
        self.assertIs(cleanup.failure, _TimingFailure.CLEANUP_ERROR)
        self.assertIsNone(harness.measurement.take_pending_result())


class FakeWorker:
    def __init__(self, **_kwargs: object) -> None:
        self.start_calls = 0
        self.submit_calls = 0
        self.stop_calls = 0
        self.start_callback: object | None = None
        self.transaction_callback: object | None = None
        self.cleanup_callback: object | None = None
        self.start_result: object = True
        self.submit_result: object = True
        self.stop_result: object = True

    def start(self, _request: object, callback: object) -> object:
        self.start_calls += 1
        self.start_callback = callback
        return self.start_result

    def submit(self, _request: object, callback: object) -> object:
        self.submit_calls += 1
        self.transaction_callback = callback
        return self.submit_result

    def stop(self, _request: object, callback: object) -> object:
        self.stop_calls += 1
        self.cleanup_callback = callback
        return self.stop_result


def fake_measurement() -> tuple[TargetLockTimingMeasurement, FakeWorker]:
    p4 = Harness()
    worker = FakeWorker()

    def factory(**kwargs: object) -> FakeWorker:
        del kwargs
        return worker

    measurement = TargetLockTimingMeasurement(
        prepared_state=_PreparedTargetState.PRESENT,
        profile=p4.profile,
        thread_factory=p4.thread_factory,
        session_factory=p4._session_factory,
        identity_factory=lambda: p4.identity,
        foreground_factory=lambda: p4.foreground,
        read_path_factory=lambda: p4.read_path_callable,
        observation_factory=lambda: p4.observation_callable,
        monotonic_clock=SequenceClock(list(range(100, 116))),
        control_dispatcher=p4.dispatcher,
        worker_factory=factory,
    )
    return measurement, worker


class CallbackRaceTests(TestCase):
    def test_queued_stop_authorization_discards_submission_with_zero_reads(self) -> None:
        measurement, worker = fake_measurement()
        terminals: list[object] = []
        cleanups: list[object] = []
        self.assertTrue(measurement.start(terminals.append, cleanups.append, lambda: None))
        worker.start_callback(  # type: ignore[operator]
            _StartupResult(1, 1, TargetLockMonitorReason.WAITING)
        )
        self.assertEqual(worker.submit_calls, 1)
        self.assertTrue(measurement.authorize_cleanup())
        self.assertEqual(worker.stop_calls, 1)
        self.assertEqual(terminals, [])

    def test_duplicate_stale_wrong_context_and_post_stop_callbacks_do_not_reorder_cleanup(self) -> None:
        measurement, worker = fake_measurement()
        terminals: list[object] = []
        cleanups: list[object] = []
        self.assertTrue(measurement.start(terminals.append, cleanups.append, lambda: None))
        good = _StartupResult(1, 1, TargetLockMonitorReason.WAITING)
        worker.start_callback(good)  # type: ignore[operator]
        worker.start_callback(good)  # type: ignore[operator]
        self.assertEqual(worker.stop_calls, 0)
        self.assertEqual(len(terminals), 1)
        self.assertIs(terminals[0].failure, _TimingFailure.CALLBACK_ERROR)
        self.assertTrue(measurement.authorize_cleanup())
        self.assertEqual(worker.stop_calls, 1)
        wrong = _TransactionResult(
            2,
            1,
            1,
            100,
            TargetLockMonitorReason.TARGET_PRESENT,
            TargetLockFactState.PRESENT,
        )
        worker.transaction_callback(wrong)  # type: ignore[operator]
        self.assertEqual(worker.stop_calls, 1)

        measurement2, worker2 = fake_measurement()
        terminal2: list[object] = []
        measurement2.start(terminal2.append, lambda _result: None, lambda: None)
        thread = Thread(
            target=lambda: worker2.start_callback(good)  # type: ignore[operator]
        )
        thread.start()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(worker2.stop_calls, 0)
        measurement2._dispatcher.deliver_next()  # type: ignore[attr-defined]
        self.assertEqual(len(terminal2), 1)
        self.assertIs(terminal2[0].failure, _TimingFailure.CALLBACK_ERROR)

    def test_terminal_callback_exception_invokes_owner_fallback_before_cleanup(self) -> None:
        measurement, worker = fake_measurement()
        events: list[str] = []

        def terminal(_result: object) -> None:
            events.append("terminal callback")
            raise RuntimeError("private")

        def fallback() -> None:
            events.append("P2 stop")
            self.assertTrue(measurement.authorize_cleanup())
            events.append("P4 stop")

        self.assertTrue(measurement.start(terminal, lambda _result: None, fallback))
        worker.start_callback(object())  # type: ignore[operator]
        self.assertEqual(events, ["terminal callback", "P2 stop", "P4 stop"])
        self.assertEqual(worker.stop_calls, 1)

    def test_cleanup_delivery_is_at_most_once_and_waits_for_worker_termination(self) -> None:
        measurement, worker = fake_measurement()
        terminal: list[object] = []
        cleanup: list[object] = []
        measurement.start(terminal.append, cleanup.append, lambda: None)
        worker.start_callback(object())  # type: ignore[operator]
        self.assertTrue(measurement.authorize_cleanup())
        result = _CleanupResult(1, 1, _CleanupOutcome.COMPLETED)
        worker.cleanup_callback(result)  # type: ignore[operator]
        self.assertEqual(cleanup, [])
        measurement._termination_delivery_active = False
        measurement._termination_consumed = True
        measurement._deliver_cleanup_if_complete()
        worker.cleanup_callback(result)  # type: ignore[operator]
        self.assertEqual(len(cleanup), 1)
        self.assertIs(cleanup[0].failure, _TimingFailure.MALFORMED_RESULT)


class ConstructionBoundaryTests(TestCase):
    def build_lazy(
        self,
        worker_factory: object,
    ) -> tuple[TargetLockTimingMeasurement, Harness]:
        p4 = Harness()
        measurement = TargetLockTimingMeasurement(
            prepared_state=_PreparedTargetState.PRESENT,
            profile=p4.profile,
            thread_factory=p4.thread_factory,
            session_factory=p4._session_factory,
            identity_factory=lambda: p4.identity,
            foreground_factory=lambda: p4.foreground,
            read_path_factory=lambda: p4.read_path_callable,
            observation_factory=lambda: p4.observation_callable,
            monotonic_clock=SequenceClock(list(range(100, 116))),
            control_dispatcher=p4.dispatcher,
            worker_factory=worker_factory,  # type: ignore[arg-type]
        )
        return measurement, p4

    def test_adapter_construction_is_harmless_and_defers_worker_factory(self) -> None:
        calls: list[str] = []

        def factory(**_kwargs: object) -> object:
            calls.append("worker construction")
            raise RuntimeError("synthetic worker construction failure")

        measurement, p4 = self.build_lazy(factory)
        self.assertEqual(calls, [])
        self.assertEqual(p4.session_calls, 0)
        self.assertEqual(p4.thread_factory.threads, [])
        terminal: list[object] = []
        cleanup: list[_TimingCleanupResult] = []
        self.assertFalse(
            measurement.start(terminal.append, cleanup.append, lambda: None)
        )
        self.assertEqual(calls, ["worker construction"])
        self.assertEqual(terminal, [])
        self.assertTrue(measurement.authorize_cleanup())
        self.assertEqual(
            cleanup,
            [_TimingCleanupResult(1, _TimingWorkerCleanup.COMPLETED, _TimingFailure.STARTUP_REFUSED)],
        )
        self.assertEqual(p4.session_calls, 0)

    def test_worker_refusal_or_raise_before_thread_has_exact_no_resource_cleanup(self) -> None:
        for raises in (False, True):
            with self.subTest(raises=raises):
                class RefusingWorker(FakeWorker):
                    def start(self, _request: object, callback: object) -> object:
                        self.start_calls += 1
                        self.start_callback = callback
                        if raises:
                            raise RuntimeError("synthetic start failure")
                        return False

                    def stop(self, _request: object, callback: object) -> object:
                        self.stop_calls += 1
                        self.cleanup_callback = callback
                        return False

                worker = RefusingWorker()
                measurement, p4 = self.build_lazy(lambda **_kwargs: worker)
                cleanups: list[_TimingCleanupResult] = []
                self.assertFalse(
                    measurement.start(lambda _value: None, cleanups.append, lambda: None)
                )
                self.assertTrue(measurement.authorize_cleanup())
                self.assertEqual(worker.stop_calls, 1)
                self.assertEqual(cleanups[0].worker_cleanup, _TimingWorkerCleanup.COMPLETED)
                self.assertIs(cleanups[0].failure, _TimingFailure.STARTUP_REFUSED)
                self.assertEqual(p4.session_calls, 0)

    def test_partial_started_resource_is_retained_until_cleanup_and_thread_exit(self) -> None:
        events: list[str] = []

        class PartialWorker(FakeWorker):
            def __init__(self, **kwargs: object) -> None:
                super().__init__(**kwargs)
                self.thread_factory = kwargs["thread_factory"]
                self.release = Event()
                self.thread: Thread | None = None

            def start(self, _request: object, callback: object) -> object:
                self.start_callback = callback
                self.thread = self.thread_factory(self.release.wait)  # type: ignore[operator]
                self.thread.start()
                events.append("partial resource started")
                raise RuntimeError("synthetic partial startup")

            def stop(self, _request: object, callback: object) -> object:
                events.append("partial resource cleanup")
                self.release.set()
                callback(_CleanupResult(1, 1, _CleanupOutcome.COMPLETED))  # type: ignore[operator]
                return True

        holder: list[PartialWorker] = []

        def factory(**kwargs: object) -> PartialWorker:
            worker = PartialWorker(**kwargs)
            holder.append(worker)
            return worker

        measurement, p4 = self.build_lazy(factory)
        cleanups: list[_TimingCleanupResult] = []
        self.assertFalse(
            measurement.start(lambda _value: None, cleanups.append, lambda: None)
        )
        self.assertEqual(events, ["partial resource started"])
        self.assertTrue(measurement.authorize_cleanup())
        self.assertEqual(events[-1], "partial resource cleanup")
        worker = holder[0]
        assert worker.thread is not None
        worker.thread.join(timeout=2)
        self.assertFalse(worker.thread.is_alive())
        self.assertEqual(cleanups, [])
        self.assertTrue(p4.dispatcher.wait_for_items())
        p4.dispatcher.deliver_next()
        self.assertEqual(cleanups[0].worker_cleanup, _TimingWorkerCleanup.COMPLETED)
        self.assertIs(cleanups[0].failure, _TimingFailure.STARTUP_REFUSED)
        self.assertEqual(p4.session_calls, 0)


class CliAndIsolationTests(TestCase):
    REQUIRED = [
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

    def test_cli_is_explicit_has_no_default_and_requires_every_prerequisite(self) -> None:
        args = parse_args(self.REQUIRED)
        self.assertTrue(args.measure_target_lock_timing_once)
        self.assertEqual(args.timing_target_state, "absent")
        self.assertIsNone(parse_args([]).timing_target_state)
        cases = [
            [item for item in self.REQUIRED if item not in {"--timing-target-state", "absent"}],
            self.REQUIRED[:2] + ["unknown"] + self.REQUIRED[3:],
        ]
        for flag in (
            "--build-profile",
            "--verify-read-path",
            "--observation-profile",
            "--target-observation-profile",
        ):
            values = list(self.REQUIRED)
            index = values.index(flag)
            del values[index:index + (1 if flag == "--verify-read-path" else 2)]
            cases.append(values)
        for values in cases:
            with self.subTest(values=values), self.assertRaises(SystemExit):
                parse_args(values)

    def test_cli_mutual_exclusion_covers_every_existing_mode(self) -> None:
        conflicts = (
            ["--smoke-test"],
            ["--observe-active-slot"],
            ["--observe-target-lock"],
            ["--verify-active-combo-component"],
            ["--observe-combo-signal-candidates"],
            ["--observe-inactive-combo-signal-candidates"],
            ["--match-combo-correlation"],
            ["--arm-inactive-combo-signal-candidates"],
            ["--global-observation-hotkey"],
            ["--combo-verifier-profile", "combo.json"],
            ["--combo-signal-candidate-profile", "signal.json"],
            ["--combo-correlation-profile", "correlation.json"],
            ["--inactive-party-slot", "1"],
        )
        for conflict in conflicts:
            with self.subTest(conflict=conflict), self.assertRaises(SystemExit):
                parse_args(self.REQUIRED + conflict)
        with self.assertRaises(SystemExit):
            parse_args(["--timing-target-state", "present"])

    def test_live_intent_includes_only_the_explicit_timing_flag(self) -> None:
        common = {
            "verify_read_path_requested": False,
            "observe_active_slot_requested": False,
            "observe_target_lock_requested": False,
            "verify_active_combo_component_requested": False,
            "observe_combo_signal_candidates_requested": False,
            "observe_inactive_combo_signal_candidates_requested": False,
            "arm_inactive_combo_signal_candidates_requested": False,
            "global_observation_hotkey_requested": False,
            "match_combo_correlation_requested": False,
            "monitor_target_lock_requested": False,
        }
        self.assertFalse(
            _live_intent(
                None,
                measure_target_lock_timing_once_requested=False,
                **common,
            )
        )
        self.assertTrue(
            _live_intent(
                None,
                measure_target_lock_timing_once_requested=True,
                **common,
            )
        )

    def test_metadata_is_validated_before_loaders_and_uses_only_three_profiles(self) -> None:
        args = live_args(
            measure_target_lock_timing_once=True,
            timing_target_state=True,
            verify_read_path=True,
            observation_profile=Path("active.json"),
            target_observation_profile=Path("target.json"),
        )
        patches = metadata_patches([])
        with patches[0] as build_load, self.assertRaises(ValueError):
            _validate_live_metadata(args)  # type: ignore[arg-type]
        build_load.assert_not_called()

        events: list[str] = []
        args.timing_target_state = "present"
        patches = metadata_patches(events)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            metadata = _validate_live_metadata(args)  # type: ignore[arg-type]
        self.assertEqual(events, ["metadata:build", "metadata:active", "metadata:target"])
        self.assertEqual(metadata.timing_target_state, "present")

    def test_plain_app_import_does_not_import_adapter_or_p4(self) -> None:
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(ROOT / "src")
        script = (
            "import sys; import dragonsword_accessibility.app; "
            "assert 'dragonsword_accessibility.services.target_lock_timing_measurement' "
            "not in sys.modules; "
            "assert 'dragonsword_accessibility.services.target_lock_session_worker' "
            "not in sys.modules; "
            "assert 'dragonsword_accessibility.services.target_lock_monitor_runtime' "
            "not in sys.modules"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_p5_path_has_direct_references_and_no_resolution_evasion(self) -> None:
        adapter_path = (
            ROOT
            / "src"
            / "dragonsword_accessibility"
            / "services"
            / "target_lock_timing_measurement.py"
        )
        adapter = adapter_path.read_text(encoding="utf-8")
        app = (ROOT / "src" / "dragonsword_accessibility" / "app.py").read_text(
            encoding="utf-8"
        )
        adapter_tree = ast.parse(adapter)
        imports = [
            node
            for node in ast.walk(adapter_tree)
            if isinstance(node, ast.ImportFrom)
            and node.module
            == "dragonsword_accessibility.services.target_lock_session_worker"
        ]
        constructions = [
            node
            for node in ast.walk(adapter_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "TargetLockSessionWorker"
        ]
        self.assertEqual(len(imports), 1)
        self.assertEqual(len(constructions), 1)
        self.assertNotIn("TargetLockSessionWorker", app)
        for source in (adapter, app):
            for forbidden in (
                "importlib",
                "import_module",
                '"TargetLock" +',
                '"target_lock_" +',
                '"validate_loaded_" +',
            ):
                self.assertNotIn(forbidden, source)
        for tree in (adapter_tree, ast.parse(app)):
            concealed_calls = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"exec", "eval"}
            ]
            self.assertEqual(concealed_calls, [])
        self.assertNotIn("_build_contract", app)
        self.assertIn("validate_loaded_profile(profile, locator, handle_backend)", app)

    def test_no_scheduler_native_selection_persistence_automation_input_or_capture(self) -> None:
        source = (
            ROOT
            / "src"
            / "dragonsword_accessibility"
            / "services"
            / "target_lock_timing_measurement.py"
        ).read_text(encoding="utf-8")
        for forbidden in (
            "QTimer",
            "Timer(",
            "sleep(",
            "poll",
            "TargetLockMonitorCoordinator",
            "TargetLockFact(",
            "EngineSnapshot",
            "SendInput",
            "screenshot",
            "clipboard",
            "open(",
            "write_text",
            "write_bytes",
            "__del__",
            "requests.",
            "socket",
            "ctypes",
        ):
            self.assertNotIn(forbidden, source)


class InjectedLeaseBackend:
    def __init__(
        self,
        events: list[str],
        *,
        acquisition: _AcquisitionOutcome = _AcquisitionOutcome.ACQUIRED,
        release: _ReleaseOutcome = _ReleaseOutcome.RELEASED,
    ) -> None:
        self.events = events
        self.acquisition = acquisition
        self.release = release

    def request_acquire(self, generation: int, callback: object) -> bool:
        self.events.append("acquire")
        return callback(_AcquisitionResult(generation, self.acquisition)) is True  # type: ignore[operator]

    def request_release(self, generation: int, callback: object) -> bool:
        self.events.append("physical release")
        return callback(_ReleaseResult(generation, self.release)) is True  # type: ignore[operator]


class DeferredReleaseBackend(InjectedLeaseBackend):
    def __init__(self, events: list[str]) -> None:
        super().__init__(events)
        self.release_generation: int | None = None
        self.release_callback: object | None = None

    def request_release(self, generation: int, callback: object) -> bool:
        self.events.append("physical release requested")
        self.release_generation = generation
        self.release_callback = callback
        return True

    def deliver_release(self, result: object | None = None) -> bool:
        if self.release_callback is None or self.release_generation is None:
            raise AssertionError("release was not requested")
        delivered = result or _ReleaseResult(
            self.release_generation,
            _ReleaseOutcome.RELEASED,
        )
        return self.release_callback(delivered) is True  # type: ignore[operator]


class FaultingReleaseBackend(InjectedLeaseBackend):
    def __init__(self, events: list[str], mode: str) -> None:
        super().__init__(events)
        self.mode = mode

    def request_release(self, generation: int, callback: object) -> object:
        self.events.append("physical release requested")
        if self.mode == "raise":
            raise RuntimeError("synthetic release request failure")
        if self.mode == "refuse":
            return False
        if self.mode == "malformed_return":
            return "accepted"
        if self.mode == "malformed_delivery":
            callback(object())  # type: ignore[operator]
            return True
        raise AssertionError("unknown release mode")


class RecordingCoordinator(ObservationLeaseCoordinator):
    def __init__(self, *, events: list[str], **kwargs: object) -> None:
        self.events = events
        super().__init__(**kwargs)  # type: ignore[arg-type]

    @property
    def status(self) -> object:
        value = super().status
        self.events.append(f"status:{value.state.value}:{value.reason.value}:{value.cleanup_pending}")
        return value

    def claim_protected_owner(self) -> int | None:
        self.events.append("owner claim")
        return super().claim_protected_owner()

    def stop(self) -> bool:
        self.events.append("P2 stop")
        return super().stop()

    def owner_cleanup_complete(self, generation: int, succeeded: bool) -> bool:
        self.events.append("owner cleanup acknowledgement")
        return super().owner_cleanup_complete(generation, succeeded)


class FaultingCoordinator(RecordingCoordinator):
    def __init__(self, *, mode: str, **kwargs: object) -> None:
        self.mode = mode
        super().__init__(**kwargs)

    def stop(self) -> object:
        if self.mode == "stop_raise":
            self.events.append("P2 stop")
            raise RuntimeError("synthetic stop failure")
        if self.mode == "stop_refuse":
            self.events.append("P2 stop")
            return False
        if self.mode == "stop_malformed":
            self.events.append("P2 stop")
            return "stopped"
        return super().stop()

    def owner_cleanup_complete(self, generation: int, succeeded: bool) -> object:
        if self.mode == "ack_raise":
            self.events.append("owner cleanup acknowledgement")
            raise RuntimeError("synthetic acknowledgement failure")
        if self.mode == "ack_refuse":
            self.events.append("owner cleanup acknowledgement")
            return False
        if self.mode == "ack_malformed":
            self.events.append("owner cleanup acknowledgement")
            return "accepted"
        return super().owner_cleanup_complete(generation, succeeded)


class FakeApplication:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def quit(self) -> None:
        self.events.append("quit")


class FakeHandshakeMeasurement:
    def __init__(
        self,
        events: list[str],
        *,
        terminal_failure: _TimingFailure | None = None,
        cleanup: _TimingWorkerCleanup = _TimingWorkerCleanup.COMPLETED,
    ) -> None:
        self.events = events
        self.terminal_failure = terminal_failure
        self.cleanup = cleanup
        self.start_calls = 0
        self.stop_calls = 0
        self.pending = pending_result()
        self.cleanup_callback: object | None = None

    def start(self, terminal: object, cleanup: object, _fallback: object) -> bool:
        self.start_calls += 1
        self.cleanup_callback = cleanup
        self.events.append("worker start")
        self.events.append("transaction terminal")
        terminal(_TimingTerminalNotification(1, self.terminal_failure))  # type: ignore[operator]
        return True

    def authorize_cleanup(self) -> bool:
        self.stop_calls += 1
        self.events.append("P4 worker stop")
        self.events.append("session close")
        failure = (
            None
            if self.cleanup is _TimingWorkerCleanup.COMPLETED
            else _TimingFailure.CLEANUP_ERROR
        )
        self.cleanup_callback(  # type: ignore[operator]
            _TimingCleanupResult(1, self.cleanup, failure)
        )
        return True

    def take_pending_result(self) -> _PendingTimingResult | None:
        self.events.append("pending consumed")
        return self.pending


class ApplicationLifecycleTests(TestCase):
    def timing_args(self) -> object:
        return live_args(
            measure_target_lock_timing_once=True,
            timing_target_state="present",
            verify_read_path=True,
            observation_profile=Path("active.json"),
            target_observation_profile=Path("target.json"),
        )

    def build_owner(
        self,
        events: list[str],
        *,
        terminal_failure: _TimingFailure | None = None,
        cleanup: _TimingWorkerCleanup = _TimingWorkerCleanup.COMPLETED,
        acquisition: _AcquisitionOutcome = _AcquisitionOutcome.ACQUIRED,
        release: _ReleaseOutcome = _ReleaseOutcome.RELEASED,
    ) -> _TargetLockTimingApplicationResources:
        def backend_factory() -> object:
            events.append("lease backend constructed")
            return InjectedLeaseBackend(
                events,
                acquisition=acquisition,
                release=release,
            )

        def coordinator_factory(**kwargs: object) -> object:
            events.append("coordinator constructed")
            return RecordingCoordinator(events=events, **kwargs)

        def measurement_factory(*_args: object) -> object:
            events.append("protected measurement constructed")
            return FakeHandshakeMeasurement(
                events,
                terminal_failure=terminal_failure,
                cleanup=cleanup,
            )

        patches = metadata_patches(events)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            return _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=backend_factory,
                lease_coordinator_factory=coordinator_factory,
                measurement_factory=measurement_factory,
            )

    def strict_profile_patches(self, harness: Harness, events: list[str]) -> tuple[object, ...]:
        def loaded(name: str, value: object) -> object:
            events.append(f"metadata:{name}")
            return value

        return (
            mock.patch(
                "dragonsword_accessibility.app.BuildProfile.load",
                side_effect=lambda _path: loaded("build", harness.profile),
            ),
            mock.patch(
                "dragonsword_accessibility.app.ActiveSlotObservationProfile.load",
                side_effect=lambda _path: loaded("active", harness.active_profile),
            ),
            mock.patch(
                "dragonsword_accessibility.app.TargetObservationProfile.load",
                side_effect=lambda _path: loaded("target", harness.target_profile),
            ),
        )

    def test_exact_production_factory_composition_constructs_only_harmless_adapter(self) -> None:
        events: list[str] = []
        harness = Harness()

        dependencies = {
            "locator": object(),
            "handle_backend": object(),
            "foreground_service": object(),
            "reader_factory": lambda *_args: None,
            "control_dispatcher": harness.dispatcher,
            "thread_factory": lambda _target: (_ for _ in ()).throw(
                AssertionError("thread construction is a start-time operation")
            ),
            "monotonic_clock": lambda: (_ for _ in ()).throw(
                AssertionError("clock is a transaction-time operation")
            ),
        }
        patches = self.strict_profile_patches(harness, events)
        with patches[0], patches[1], patches[2]:
            owner = _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: InjectedLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                measurement_factory=_default_target_lock_timing_factory,
                timing_dependencies=dependencies,
            )
        self.assertIsInstance(owner._measurement, TargetLockTimingMeasurement)  # type: ignore[attr-defined]
        self.assertIsNone(owner._measurement._worker)  # type: ignore[attr-defined]
        self.assertEqual(harness.session_calls, 0)
        self.assertEqual(harness.thread_factory.threads, [])
        stderr = io.StringIO()
        with mock.patch("sys.stderr", stderr):
            self.assertFalse(owner.shutdown())
        self.assertIsNone(owner._measurement._worker)  # type: ignore[attr-defined]
        self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
        self.assertEqual(events.count("physical release"), 1)
        self.assertNotIn("full_transaction_ns", stderr.getvalue())

    def test_reentrant_p2_stop_during_worker_factory_never_starts_returned_worker(self) -> None:
        events: list[str] = []
        harness = Harness()
        worker = FakeWorker()
        owner: _TargetLockTimingApplicationResources

        def worker_factory(**_kwargs: object) -> FakeWorker:
            events.append("worker factory entered")
            self.assertFalse(owner.shutdown())
            events.append("worker factory returned")
            return worker

        patches = self.strict_profile_patches(harness, events)
        stderr = io.StringIO()
        with patches[0], patches[1], patches[2], mock.patch("sys.stderr", stderr):
            owner = _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: InjectedLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                measurement_factory=_default_target_lock_timing_factory,
                timing_dependencies={
                    "locator": object(),
                    "handle_backend": object(),
                    "foreground_service": object(),
                    "reader_factory": lambda *_args: None,
                    "control_dispatcher": harness.dispatcher,
                    "thread_factory": harness.thread_factory,
                    "worker_factory": worker_factory,
                    "monotonic_clock": lambda: 1,
                },
            )
            self.assertFalse(owner.start())
        self.assertEqual(worker.start_calls, 0)
        self.assertEqual(worker.stop_calls, 1)
        self.assertEqual(harness.session_calls, 0)
        self.assertEqual(harness.thread_factory.threads, [])
        self.assertLess(events.index("P2 stop"), events.index("worker factory returned"))
        self.assertLess(
            events.index("worker factory returned"),
            events.index("owner cleanup acknowledgement"),
        )
        self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
        self.assertEqual(events.count("physical release"), 1)
        self.assertNotIn("_ns", stderr.getvalue())

    def test_default_factory_dependency_failure_closes_as_exact_no_resource_case(self) -> None:
        events: list[str] = []
        harness = Harness()
        patches = self.strict_profile_patches(harness, events)
        stderr = io.StringIO()
        with patches[0], patches[1], patches[2], mock.patch("sys.stderr", stderr):
            owner = _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: InjectedLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                measurement_factory=_default_target_lock_timing_factory,
                timing_dependencies={"locator": object()},
            )
        self.assertIsNone(owner._measurement)  # type: ignore[attr-defined]
        self.assertEqual(events.count("P2 stop"), 1)
        self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
        self.assertEqual(events.count("physical release"), 1)
        self.assertLess(events.index("P2 stop"), events.index("owner cleanup acknowledgement"))
        self.assertLess(
            events.index("owner cleanup acknowledgement"),
            events.index("physical release"),
        )
        payload = json.loads(stderr.getvalue())
        self.assertEqual(payload, {"reason": "measurement_construction_failed", "status": "failed"})

    def test_harmless_live_callable_construction_failure_uses_no_resource_closure(self) -> None:
        events: list[str] = []
        harness = Harness()
        patches = self.strict_profile_patches(harness, events)
        stderr = io.StringIO()
        with (
            patches[0], patches[1], patches[2],
            mock.patch(
                "dragonsword_accessibility.app.WindowsForegroundIdentityService",
                side_effect=RuntimeError("synthetic foreground adapter failure"),
            ),
            mock.patch("sys.stderr", stderr),
        ):
            owner = _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: InjectedLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                measurement_factory=_default_target_lock_timing_factory,
                timing_dependencies={
                    "locator": object(),
                    "handle_backend": object(),
                },
            )
        self.assertIsNone(owner._measurement)  # type: ignore[attr-defined]
        self.assertEqual(harness.session_calls, 0)
        self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
        self.assertEqual(events.count("physical release"), 1)
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {"reason": "measurement_construction_failed", "status": "failed"},
        )

    def test_production_worker_construction_failure_closes_after_p2_stop(self) -> None:
        events: list[str] = []
        harness = Harness()

        def worker_factory(**_kwargs: object) -> object:
            events.append("worker construction failed")
            raise RuntimeError("synthetic worker construction failure")

        patches = self.strict_profile_patches(harness, events)
        stderr = io.StringIO()
        with patches[0], patches[1], patches[2], mock.patch("sys.stderr", stderr):
            owner = _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: InjectedLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                measurement_factory=_default_target_lock_timing_factory,
                timing_dependencies={
                    "locator": object(),
                    "handle_backend": object(),
                    "foreground_service": object(),
                    "reader_factory": lambda *_args: None,
                    "control_dispatcher": harness.dispatcher,
                    "thread_factory": harness.thread_factory,
                    "worker_factory": worker_factory,
                    "monotonic_clock": lambda: 1,
                },
            )
            self.assertFalse(owner.start())
        self.assertEqual(harness.session_calls, 0)
        self.assertEqual(harness.thread_factory.threads, [])
        self.assertLess(events.index("worker construction failed"), events.index("P2 stop"))
        self.assertLess(events.index("P2 stop"), events.index("owner cleanup acknowledgement"))
        self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
        self.assertEqual(events.count("physical release"), 1)
        self.assertEqual(
            json.loads(stderr.getvalue()),
            {"reason": "worker_start_refused", "status": "failed"},
        )

    def test_constructor_raise_keeps_event_loop_alive_until_deferred_exact_release(self) -> None:
        events: list[str] = []
        backend = DeferredReleaseBackend(events)

        def measurement_factory(*_args: object) -> object:
            events.append("timing adapter constructor entered")
            raise RuntimeError("synthetic constructor failure")

        patches = metadata_patches(events)
        stderr = io.StringIO()
        with (
            patches[0], patches[1], patches[2], patches[3], patches[4], patches[5],
            mock.patch("sys.stderr", stderr),
        ):
            owner = _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: backend,
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                measurement_factory=measurement_factory,
            )
            self.assertEqual(stderr.getvalue(), "")
            self.assertNotIn("quit", events)
            self.assertTrue(owner.start())
            self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
            self.assertEqual(events.count("physical release requested"), 1)
            self.assertTrue(backend.deliver_release())
            payload = json.loads(stderr.getvalue())
            self.assertEqual(
                payload,
                {"reason": "measurement_construction_failed", "status": "failed"},
            )
            self.assertEqual(events[-1], "quit")
            before = list(events)
            self.assertFalse(backend.deliver_release())
            self.assertEqual(events, before)
        self.assertEqual(events.count("P2 stop"), 1)
        self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
        self.assertEqual(events.count("physical release requested"), 1)

    def test_reentrant_shutdown_during_factory_closes_once_without_starting_resource(self) -> None:
        events: list[str] = []

        def measurement_factory(owner: object, *_args: object) -> object:
            events.append("factory entered")
            self.assertFalse(owner.shutdown())  # type: ignore[attr-defined]
            events.append("factory returned")
            return FakeHandshakeMeasurement(events)

        patches = metadata_patches(events)
        stderr = io.StringIO()
        with (
            patches[0], patches[1], patches[2], patches[3], patches[4], patches[5],
            mock.patch("sys.stderr", stderr),
        ):
            owner = _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: InjectedLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                measurement_factory=measurement_factory,
            )
        self.assertEqual(events.count("P2 stop"), 1)
        self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
        self.assertEqual(events.count("physical release"), 1)
        self.assertNotIn("worker start", events)
        self.assertEqual(stderr.getvalue().count("\n"), 1)

    def test_stop_and_owner_acknowledgement_faults_are_categorical_and_one_shot(self) -> None:
        for mode in (
            "stop_raise",
            "stop_refuse",
            "stop_malformed",
            "ack_raise",
            "ack_refuse",
            "ack_malformed",
        ):
            with self.subTest(mode=mode):
                events: list[str] = []
                patches = metadata_patches(events)
                stderr = io.StringIO()
                with (
                    patches[0], patches[1], patches[2],
                    patches[3], patches[4], patches[5],
                    mock.patch("sys.stderr", stderr),
                ):
                    _TargetLockTimingApplicationResources(
                        FakeApplication(events),  # type: ignore[arg-type]
                        self.timing_args(),  # type: ignore[arg-type]
                        lease_backend_factory=lambda: InjectedLeaseBackend(events),
                        lease_coordinator_factory=lambda **kwargs: FaultingCoordinator(
                            events=events,
                            mode=mode,
                            **kwargs,
                        ),
                        measurement_factory=lambda *_args: (_ for _ in ()).throw(
                            RuntimeError("synthetic construction failure")
                        ),
                    )
                payload = json.loads(stderr.getvalue())
                self.assertEqual(set(payload), {"reason", "status"})
                self.assertEqual(payload["status"], "failed")
                self.assertNotIn("_ns", stderr.getvalue())
                self.assertEqual(events.count("P2 stop"), 1)
                self.assertLess(events.index("P2 stop"), events.index("quit"))
                if mode.startswith("ack_"):
                    self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
                    self.assertEqual(events.count("physical release"), 0)
                else:
                    self.assertEqual(events.count("owner cleanup acknowledgement"), 0)

    def test_release_request_faults_are_categorical_after_terminal_inspection(self) -> None:
        for mode in ("raise", "refuse", "malformed_return", "malformed_delivery"):
            with self.subTest(mode=mode):
                events: list[str] = []
                backend = FaultingReleaseBackend(events, mode)
                patches = metadata_patches(events)
                stderr = io.StringIO()
                with (
                    patches[0], patches[1], patches[2],
                    patches[3], patches[4], patches[5],
                    mock.patch("sys.stderr", stderr),
                ):
                    owner = _TargetLockTimingApplicationResources(
                        FakeApplication(events),  # type: ignore[arg-type]
                        self.timing_args(),  # type: ignore[arg-type]
                        lease_backend_factory=lambda: backend,
                        lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                            events=events, **kwargs
                        ),
                        measurement_factory=lambda *_args: (_ for _ in ()).throw(
                            RuntimeError("synthetic construction failure")
                        ),
                    )
                payload = json.loads(stderr.getvalue())
                self.assertEqual(payload, {"reason": "lease_release_error", "status": "failed"})
                self.assertTrue(owner._final_status_inspected)  # type: ignore[attr-defined]
                self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
                self.assertEqual(events.count("physical release requested"), 1)
                self.assertNotIn("_ns", stderr.getvalue())

    def test_missing_async_release_completion_keeps_closure_pending_without_output(self) -> None:
        events: list[str] = []
        backend = DeferredReleaseBackend(events)
        patches = metadata_patches(events)
        stderr = io.StringIO()
        with (
            patches[0], patches[1], patches[2], patches[3], patches[4], patches[5],
            mock.patch("sys.stderr", stderr),
        ):
            owner = _TargetLockTimingApplicationResources(
                FakeApplication(events),  # type: ignore[arg-type]
                self.timing_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: backend,
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                measurement_factory=lambda *_args: (_ for _ in ()).throw(
                    RuntimeError("synthetic construction failure")
                ),
            )
            self.assertTrue(owner.start())
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn("quit", events)
        status = owner._coordinator.status  # type: ignore[attr-defined]
        self.assertIs(status.state, ObservationLeaseState.RELEASING)
        self.assertTrue(status.cleanup_pending)

    def test_exact_success_lifecycle_and_output_after_exact_release(self) -> None:
        events: list[str] = []
        owner = self.build_owner(events)
        stream = io.StringIO()
        with mock.patch("sys.stdout", stream):
            self.assertTrue(owner.start())
        output = json.loads(stream.getvalue())
        self.assertEqual(output["worker_cleanup"], "completed")
        terminal = events.index("transaction terminal")
        p2_stop = events.index("P2 stop")
        p4_stop = events.index("P4 worker stop")
        session_close = events.index("session close")
        acknowledgement = events.index("owner cleanup acknowledgement")
        release = events.index("physical release")
        final_status = max(
            index
            for index, value in enumerate(events)
            if value == "status:STOPPED:RELEASED:False"
        )
        pending = events.index("pending consumed")
        self.assertLess(terminal, p2_stop)
        self.assertLess(p2_stop, p4_stop)
        self.assertLess(p2_stop, session_close)
        self.assertLess(session_close, acknowledgement)
        self.assertLess(acknowledgement, release)
        self.assertLess(release, final_status)
        self.assertLess(final_status, pending)
        self.assertTrue(owner.shutdown())

    def test_terminal_failure_uses_same_order_and_emits_no_durations(self) -> None:
        events: list[str] = []
        owner = self.build_owner(events, terminal_failure=_TimingFailure.TRANSACTION_FAILED)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            self.assertFalse(owner.start())
        self.assertEqual(stdout.getvalue(), "")
        payload = json.loads(stderr.getvalue())
        self.assertEqual(set(payload), {"reason", "status"})
        self.assertEqual(payload["reason"], "transaction_failed")
        self.assertLess(events.index("P2 stop"), events.index("P4 worker stop"))
        self.assertLess(events.index("session close"), events.index("owner cleanup acknowledgement"))
        self.assertLess(events.index("owner cleanup acknowledgement"), events.index("physical release"))

    def test_cleanup_or_release_uncertainty_emits_no_durations(self) -> None:
        for cleanup, release in (
            (_TimingWorkerCleanup.ERROR, _ReleaseOutcome.RELEASED),
            (_TimingWorkerCleanup.COMPLETED, _ReleaseOutcome.ERROR),
        ):
            with self.subTest(cleanup=cleanup, release=release):
                events: list[str] = []
                owner = self.build_owner(events, cleanup=cleanup, release=release)
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
                    self.assertFalse(owner.start())
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(set(json.loads(stderr.getvalue())), {"reason", "status"})
                self.assertNotIn("pending consumed", events)

    def test_metadata_and_acquisition_failure_construct_no_protected_work(self) -> None:
        events: list[str] = []
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(_LiveApplicationError):
            self.build_owner(events, acquisition=_AcquisitionOutcome.BUSY)
        self.assertNotIn("protected measurement constructed", events)

        args = self.timing_args()
        args.timing_target_state = True
        backend = mock.Mock()
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(_LiveApplicationError):
            _TargetLockTimingApplicationResources(
                FakeApplication([]),  # type: ignore[arg-type]
                args,  # type: ignore[arg-type]
                lease_backend_factory=backend,
            )
        backend.assert_not_called()

    def test_output_failure_does_not_repeat_cleanup_acknowledgement_or_release(self) -> None:
        events: list[str] = []
        owner = self.build_owner(events)
        emissions: list[str] = []

        def controlled_print(*_values: object, **kwargs: object) -> None:
            if kwargs.get("file") is None:
                raise OSError("synthetic stdout failure")
            emissions.append("failure")

        with mock.patch("builtins.print", side_effect=controlled_print):
            self.assertFalse(owner.start())
        self.assertEqual(emissions, ["failure"])
        self.assertEqual(events.count("owner cleanup acknowledgement"), 1)
        self.assertEqual(events.count("physical release"), 1)
        self.assertFalse(owner.shutdown())


if __name__ == "__main__":
    import unittest

    unittest.main()
