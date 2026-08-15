from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import FrozenInstanceError, fields
from enum import Enum, IntEnum
import inspect
from pathlib import Path
from threading import Thread, current_thread
from typing import get_type_hints
import unittest

from dragonsword_accessibility.models import (
    ObservationLeaseReason,
    ObservationLeaseState,
    ObservationLeaseStatus,
)
from dragonsword_accessibility.services.observation_lease import (
    ObservationLeaseCoordinator,
    _AcquisitionOutcome,
    _AcquisitionResult,
    _ObservationLeaseBackend,
    _ReleaseOutcome,
    _ReleaseResult,
)


ROOT = Path(__file__).resolve().parents[1]
MAX_GENERATION = (1 << 63) - 1


class ForeignEnum(Enum):
    VALUE = 1


class ForeignIntEnum(IntEnum):
    VALUE = 1


class IntSubclass(int):
    pass


class AcquisitionResultSubclass(_AcquisitionResult):
    pass


class ReleaseResultSubclass(_ReleaseResult):
    pass


class DuckAcquisitionResult:
    generation = 1
    outcome = _AcquisitionOutcome.ACQUIRED


class DuckReleaseResult:
    generation = 1
    outcome = _ReleaseOutcome.RELEASED


def call_on_other_thread(callback: Callable[[], object]) -> object:
    results: list[object] = []
    errors: list[BaseException] = []

    def invoke() -> None:
        try:
            results.append(callback())
        except BaseException as error:
            errors.append(error)

    thread = Thread(target=invoke)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]
    if len(results) != 1:
        raise AssertionError("cross-thread call did not return exactly once")
    return results[0]


class FakeBackend:
    def __init__(self, log: list[str] | None = None) -> None:
        self.log = log if log is not None else []
        self.acquire_return: object = True
        self.release_return: object = True
        self.acquire_error: Exception | None = None
        self.release_error: Exception | None = None
        self.inline_acquire: object | None = None
        self.inline_release: object | None = None
        self.acquire_callback: object | None = None
        self.release_callback: object | None = None
        self.acquire_callback_return: object | None = None
        self.release_callback_return: object | None = None
        self.acquire_calls = 0
        self.release_calls = 0
        self.acquire_generations: list[int] = []
        self.release_generations: list[int] = []
        self.acquire_context: object | None = None
        self.release_context: object | None = None

    def request_acquire(self, generation: int, callback: object) -> object:
        self.acquire_calls += 1
        self.acquire_generations.append(generation)
        self.acquire_context = current_thread()
        self.log.append("acquire")
        self.acquire_callback = callback
        if self.inline_acquire is not None:
            self.acquire_callback_return = callback(self.inline_acquire)  # type: ignore[operator]
        if self.acquire_error is not None:
            raise self.acquire_error
        return self.acquire_return

    def request_release(self, generation: int, callback: object) -> object:
        self.release_calls += 1
        self.release_generations.append(generation)
        self.release_context = current_thread()
        self.log.append("release")
        self.release_callback = callback
        if self.inline_release is not None:
            self.release_callback_return = callback(self.inline_release)  # type: ignore[operator]
        if self.release_error is not None:
            raise self.release_error
        return self.release_return

    def deliver_acquire(self, result: object) -> bool:
        if self.acquire_callback is None:
            raise AssertionError("no acquisition callback")
        return self.acquire_callback(result)  # type: ignore[operator,no-any-return]

    def deliver_release(self, result: object) -> bool:
        if self.release_callback is None:
            raise AssertionError("no release callback")
        return self.release_callback(result)  # type: ignore[operator,no-any-return]


class Sink:
    def __init__(self) -> None:
        self.items: list[ObservationLeaseStatus] = []
        self.raise_on: int | None = None
        self.action: object | None = None

    def __call__(self, status: ObservationLeaseStatus) -> None:
        self.items.append(status)
        if self.action is not None:
            self.action(status)  # type: ignore[operator]
        if self.raise_on == len(self.items):
            raise RuntimeError("private delivery exception text")


def bundle(
    *,
    backend: FakeBackend | None = None,
    sink: Sink | None = None,
) -> tuple[ObservationLeaseCoordinator, FakeBackend, Sink]:
    selected_backend = backend or FakeBackend()
    selected_sink = sink or Sink()
    coordinator = ObservationLeaseCoordinator(
        backend=selected_backend,  # type: ignore[arg-type]
        sink=selected_sink,
    )
    return coordinator, selected_backend, selected_sink


def acquired_bundle(
    *,
    backend: FakeBackend | None = None,
    sink: Sink | None = None,
) -> tuple[ObservationLeaseCoordinator, FakeBackend, Sink, int]:
    coordinator, selected_backend, selected_sink = bundle(
        backend=backend,
        sink=sink,
    )
    assert coordinator.request_acquire() is True
    assert selected_backend.deliver_acquire(
        _AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)
    ) is True
    return coordinator, selected_backend, selected_sink, 1


class ObservationLeaseModelTests(unittest.TestCase):
    def test_exact_enum_names_and_unique_values(self) -> None:
        self.assertEqual(
            list(ObservationLeaseState.__members__),
            [
                "NOT_REQUESTED", "ACQUIRING", "ACQUIRED", "STOPPING",
                "RELEASING", "STOPPED", "REFUSED", "ERROR",
            ],
        )
        self.assertEqual(
            list(ObservationLeaseReason.__members__),
            [
                "NOT_REQUESTED", "ACQUIRE_REQUESTED", "ACQUIRED", "BUSY",
                "ABANDONED", "ACQUIRE_REFUSED", "ACQUIRE_ERROR",
                "STOP_REQUESTED", "ACQUIRE_CANCELLATION_PENDING",
                "OWNER_CLEANUP_PENDING", "RELEASE_REQUESTED", "RELEASED",
                "OWNER_CLEANUP_ERROR", "RELEASE_ERROR",
                "MALFORMED_BACKEND_RESULT", "CONTROL_CONTEXT_ERROR",
                "DELIVERY_ERROR",
            ],
        )
        self.assertEqual(len({item.value for item in ObservationLeaseState}), 8)
        self.assertEqual(len({item.value for item in ObservationLeaseReason}), 17)
        self.assertEqual(len(ObservationLeaseState.__members__), 8)
        self.assertEqual(len(ObservationLeaseReason.__members__), 17)
        self.assertFalse(hasattr(ObservationLeaseState, "RELEASED"))

    def test_frozen_exact_three_field_status_contract(self) -> None:
        status = ObservationLeaseStatus(
            ObservationLeaseState.NOT_REQUESTED,
            ObservationLeaseReason.NOT_REQUESTED,
            False,
        )
        self.assertEqual(
            [field.name for field in fields(status)],
            ["state", "reason", "cleanup_pending"],
        )
        with self.assertRaises(FrozenInstanceError):
            status.cleanup_pending = True  # type: ignore[misc]
        forbidden = {
            "generation", "mutex", "handle", "pid", "thread_identifier",
            "session_identity", "path", "digest", "native_result", "error",
            "exception", "timestamp", "history",
        }
        self.assertTrue(forbidden.isdisjoint({field.name for field in fields(status)}))

    def test_complete_coherent_status_matrix(self) -> None:
        expected = {
            (ObservationLeaseState.NOT_REQUESTED, ObservationLeaseReason.NOT_REQUESTED, False),
            (ObservationLeaseState.ACQUIRING, ObservationLeaseReason.ACQUIRE_REQUESTED, False),
            (ObservationLeaseState.ACQUIRED, ObservationLeaseReason.ACQUIRED, False),
            (ObservationLeaseState.STOPPING, ObservationLeaseReason.ACQUIRE_CANCELLATION_PENDING, True),
            (ObservationLeaseState.STOPPING, ObservationLeaseReason.OWNER_CLEANUP_PENDING, True),
            (ObservationLeaseState.STOPPING, ObservationLeaseReason.DELIVERY_ERROR, True),
            (ObservationLeaseState.RELEASING, ObservationLeaseReason.RELEASE_REQUESTED, True),
            (ObservationLeaseState.RELEASING, ObservationLeaseReason.DELIVERY_ERROR, True),
            (ObservationLeaseState.STOPPED, ObservationLeaseReason.STOP_REQUESTED, False),
            (ObservationLeaseState.STOPPED, ObservationLeaseReason.RELEASED, False),
            (ObservationLeaseState.REFUSED, ObservationLeaseReason.BUSY, False),
            (ObservationLeaseState.REFUSED, ObservationLeaseReason.ABANDONED, False),
            (ObservationLeaseState.REFUSED, ObservationLeaseReason.ACQUIRE_REFUSED, False),
            (ObservationLeaseState.ERROR, ObservationLeaseReason.ACQUIRE_ERROR, False),
            (ObservationLeaseState.ERROR, ObservationLeaseReason.ACQUIRE_ERROR, True),
            (ObservationLeaseState.ERROR, ObservationLeaseReason.OWNER_CLEANUP_ERROR, True),
            (ObservationLeaseState.ERROR, ObservationLeaseReason.RELEASE_ERROR, True),
            (ObservationLeaseState.ERROR, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, True),
            (ObservationLeaseState.ERROR, ObservationLeaseReason.CONTROL_CONTEXT_ERROR, False),
            (ObservationLeaseState.ERROR, ObservationLeaseReason.CONTROL_CONTEXT_ERROR, True),
            (ObservationLeaseState.ERROR, ObservationLeaseReason.DELIVERY_ERROR, False),
        }
        accepted: set[tuple[ObservationLeaseState, ObservationLeaseReason, bool]] = set()
        for state in ObservationLeaseState:
            for reason in ObservationLeaseReason:
                for pending in (False, True):
                    try:
                        ObservationLeaseStatus(state, reason, pending)
                    except ValueError:
                        continue
                    accepted.add((state, reason, pending))
        self.assertEqual(accepted, expected)

    def test_strict_types_and_boolean_impostors(self) -> None:
        valid = (
            ObservationLeaseState.NOT_REQUESTED,
            ObservationLeaseReason.NOT_REQUESTED,
            False,
        )
        for values in (
            ("NOT_REQUESTED", valid[1], valid[2]),
            (1, valid[1], valid[2]),
            (True, valid[1], valid[2]),
            (ForeignEnum.VALUE, valid[1], valid[2]),
            (valid[0], "NOT_REQUESTED", valid[2]),
            (valid[0], 1, valid[2]),
            (valid[0], True, valid[2]),
            (valid[0], ForeignEnum.VALUE, valid[2]),
            (valid[0], valid[1], 0),
            (valid[0], valid[1], 1),
            (valid[0], valid[1], ForeignEnum.VALUE),
        ):
            with self.subTest(values=values), self.assertRaises(TypeError):
                ObservationLeaseStatus(*values)  # type: ignore[arg-type]


class ObservationLeaseLifecycleTests(unittest.TestCase):
    def test_initial_state_and_public_interface(self) -> None:
        coordinator, _, _ = bundle()
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.NOT_REQUESTED,
                ObservationLeaseReason.NOT_REQUESTED,
                False,
            ),
        )
        public = {
            name for name, value in inspect.getmembers(ObservationLeaseCoordinator)
            if not name.startswith("_") and (callable(value) or isinstance(value, property))
        }
        self.assertEqual(
            public,
            {"status", "request_acquire", "claim_protected_owner", "stop", "owner_cleanup_complete"},
        )
        signatures = {
            "status": get_type_hints(ObservationLeaseCoordinator.status.fget),
            "request_acquire": get_type_hints(ObservationLeaseCoordinator.request_acquire),
            "claim_protected_owner": get_type_hints(ObservationLeaseCoordinator.claim_protected_owner),
            "stop": get_type_hints(ObservationLeaseCoordinator.stop),
            "owner_cleanup_complete": get_type_hints(
                ObservationLeaseCoordinator.owner_cleanup_complete
            ),
        }
        self.assertEqual(signatures["status"], {"return": ObservationLeaseStatus})
        self.assertEqual(signatures["request_acquire"], {"return": bool})
        self.assertEqual(signatures["claim_protected_owner"], {"return": int | None})
        self.assertEqual(signatures["stop"], {"return": bool})
        self.assertEqual(
            signatures["owner_cleanup_complete"],
            {"generation": int, "succeeded": bool, "return": bool},
        )
        self.assertEqual(
            list(inspect.signature(ObservationLeaseCoordinator.owner_cleanup_complete).parameters),
            ["self", "generation", "succeeded"],
        )
        public_docs = (
            inspect.getdoc(ObservationLeaseCoordinator) or "",
            inspect.getdoc(ObservationLeaseCoordinator.status.fget) or "",
            inspect.getdoc(ObservationLeaseCoordinator.request_acquire) or "",
            inspect.getdoc(ObservationLeaseCoordinator.claim_protected_owner) or "",
            inspect.getdoc(ObservationLeaseCoordinator.stop) or "",
            inspect.getdoc(ObservationLeaseCoordinator.owner_cleanup_complete) or "",
        )
        for public_doc in public_docs:
            lowered = public_doc.lower()
            self.assertNotIn("generation", lowered)
            self.assertTrue(
                {
                    "target-lock", "target_lock", "b1", "memory", "engine",
                    "app", "ui", "native",
                }.isdisjoint(lowered.split())
            )
        self.assertEqual(
            {field.name for field in fields(_AcquisitionResult)},
            {"generation", "outcome"},
        )
        self.assertEqual(
            {field.name for field in fields(_ReleaseResult)},
            {"generation", "outcome"},
        )

    def test_private_record_and_outcome_contracts_are_exact(self) -> None:
        self.assertEqual(
            list(_AcquisitionOutcome.__members__),
            ["ACQUIRED", "BUSY", "ABANDONED", "REFUSED", "ERROR"],
        )
        self.assertEqual(
            list(_ReleaseOutcome.__members__),
            ["RELEASED", "ERROR"],
        )
        acquisition = _AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)
        release = _ReleaseResult(1, _ReleaseOutcome.RELEASED)
        with self.assertRaises(FrozenInstanceError):
            acquisition.generation = 2  # type: ignore[misc]
        with self.assertRaises(FrozenInstanceError):
            release.generation = 2  # type: ignore[misc]

    def test_asynchronous_and_inline_acquisition_success(self) -> None:
        coordinator, backend, _ = bundle()
        self.assertTrue(coordinator.request_acquire())
        self.assertIs(coordinator.status.state, ObservationLeaseState.ACQUIRING)
        self.assertTrue(backend.deliver_acquire(_AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)))
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(ObservationLeaseState.ACQUIRED, ObservationLeaseReason.ACQUIRED, False),
        )

        inline = FakeBackend()
        inline.inline_acquire = _AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)
        inline_coordinator, _, _ = bundle(backend=inline)
        self.assertTrue(inline_coordinator.request_acquire())
        self.assertIs(inline.acquire_callback_return, True)
        self.assertIs(inline_coordinator.status.state, ObservationLeaseState.ACQUIRED)

    def test_busy_abandoned_refused_and_error_outcomes(self) -> None:
        cases = (
            (_AcquisitionOutcome.BUSY, ObservationLeaseState.REFUSED, ObservationLeaseReason.BUSY, False),
            (_AcquisitionOutcome.ABANDONED, ObservationLeaseState.REFUSED, ObservationLeaseReason.ABANDONED, False),
            (_AcquisitionOutcome.REFUSED, ObservationLeaseState.REFUSED, ObservationLeaseReason.ACQUIRE_REFUSED, False),
            (_AcquisitionOutcome.ERROR, ObservationLeaseState.ERROR, ObservationLeaseReason.ACQUIRE_ERROR, True),
        )
        for outcome, state, reason, pending in cases:
            with self.subTest(outcome=outcome):
                coordinator, backend, _ = bundle()
                self.assertTrue(coordinator.request_acquire())
                self.assertTrue(backend.deliver_acquire(_AcquisitionResult(1, outcome)))
                self.assertEqual(coordinator.status, ObservationLeaseStatus(state, reason, pending))
                self.assertIsNone(coordinator.claim_protected_owner())
                self.assertEqual(backend.release_calls, 0)

    def test_acquisition_request_refusal_malformed_and_exception(self) -> None:
        cases = (
            (False, None, ObservationLeaseState.REFUSED, ObservationLeaseReason.ACQUIRE_REFUSED, False),
            (1, None, ObservationLeaseState.ERROR, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, True),
            ("True", None, ObservationLeaseState.ERROR, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, True),
            (ForeignEnum.VALUE, None, ObservationLeaseState.ERROR, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, True),
            (True, RuntimeError("private"), ObservationLeaseState.ERROR, ObservationLeaseReason.ACQUIRE_ERROR, True),
        )
        for returned, error, state, reason, pending in cases:
            with self.subTest(returned=returned, error=error):
                backend = FakeBackend()
                backend.acquire_return = returned
                backend.acquire_error = error
                coordinator, _, _ = bundle(backend=backend)
                self.assertFalse(coordinator.request_acquire())
                self.assertEqual(coordinator.status, ObservationLeaseStatus(state, reason, pending))

    def test_inline_acquisition_contradictions_are_backend_owned(self) -> None:
        cases = (
            (
                False,
                None,
                ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
            ),
            (
                1,
                None,
                ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
            ),
            (
                True,
                RuntimeError("private"),
                ObservationLeaseReason.ACQUIRE_ERROR,
            ),
        )
        for returned, error, reason in cases:
            with self.subTest(returned=returned, error=error):
                backend = FakeBackend()
                backend.acquire_return = returned
                backend.acquire_error = error
                backend.inline_acquire = _AcquisitionResult(
                    1,
                    _AcquisitionOutcome.ACQUIRED,
                )
                coordinator, _, _ = bundle(backend=backend)
                self.assertFalse(coordinator.request_acquire())
                self.assertIs(backend.acquire_callback_return, True)
                self.assertEqual(
                    coordinator.status,
                    ObservationLeaseStatus(
                        ObservationLeaseState.ERROR,
                        reason,
                        True,
                    ),
                )
                self.assertEqual(backend.release_calls, 0)
                self.assertIsNone(coordinator.claim_protected_owner())

        protocol_text = " ".join(
            (inspect.getdoc(_ObservationLeaseBackend) or "").split()
        )
        self.assertIn("backend must clean any physical acquisition", protocol_text)
        self.assertIn("must not expect a coordinator release request", protocol_text)

    def test_claim_only_once_after_acquisition(self) -> None:
        coordinator, _, _, generation = acquired_bundle()
        self.assertEqual(coordinator.claim_protected_owner(), generation)
        self.assertIsNone(coordinator.claim_protected_owner())

        pending, _, _ = bundle()
        self.assertIsNone(pending.claim_protected_owner())
        self.assertTrue(pending.request_acquire())
        self.assertIsNone(pending.claim_protected_owner())

    def test_stop_before_request_and_terminal_immutability(self) -> None:
        coordinator, backend, _ = bundle()
        self.assertTrue(coordinator.stop())
        stopped = coordinator.status
        self.assertEqual(
            stopped,
            ObservationLeaseStatus(ObservationLeaseState.STOPPED, ObservationLeaseReason.STOP_REQUESTED, False),
        )
        self.assertFalse(coordinator.stop())
        self.assertFalse(coordinator.request_acquire())
        self.assertEqual(coordinator.status, stopped)
        self.assertEqual(backend.acquire_calls, 0)

    def test_stop_outstanding_then_late_acquired_releases_without_authority(self) -> None:
        coordinator, backend, _ = bundle()
        self.assertTrue(coordinator.request_acquire())
        self.assertTrue(coordinator.stop())
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.STOPPING,
                ObservationLeaseReason.ACQUIRE_CANCELLATION_PENDING,
                True,
            ),
        )
        self.assertIsNone(coordinator.claim_protected_owner())
        self.assertTrue(backend.deliver_acquire(_AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)))
        self.assertIs(coordinator.status.state, ObservationLeaseState.RELEASING)
        self.assertEqual(backend.release_calls, 1)
        self.assertIsNone(coordinator.claim_protected_owner())

    def test_late_nonownership_results_after_stop_are_terminal_without_release(self) -> None:
        for outcome, state, reason in (
            (_AcquisitionOutcome.BUSY, ObservationLeaseState.REFUSED, ObservationLeaseReason.BUSY),
            (_AcquisitionOutcome.ABANDONED, ObservationLeaseState.REFUSED, ObservationLeaseReason.ABANDONED),
            (_AcquisitionOutcome.REFUSED, ObservationLeaseState.REFUSED, ObservationLeaseReason.ACQUIRE_REFUSED),
            (_AcquisitionOutcome.ERROR, ObservationLeaseState.ERROR, ObservationLeaseReason.ACQUIRE_ERROR),
        ):
            coordinator, backend, _ = bundle()
            self.assertTrue(coordinator.request_acquire())
            self.assertTrue(coordinator.stop())
            self.assertTrue(backend.deliver_acquire(_AcquisitionResult(1, outcome)))
            self.assertIs(coordinator.status.state, state)
            self.assertIs(coordinator.status.reason, reason)
            self.assertEqual(backend.release_calls, 0)

    def test_unclaimed_stop_releases_immediately(self) -> None:
        coordinator, backend, _, _ = acquired_bundle()
        self.assertTrue(coordinator.stop())
        self.assertEqual(backend.release_calls, 1)
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.RELEASING,
                ObservationLeaseReason.RELEASE_REQUESTED,
                True,
            ),
        )

    def test_claimed_owner_cleanup_barrier_and_call_order(self) -> None:
        log: list[str] = []
        backend = FakeBackend(log)
        coordinator, _, _, generation = acquired_bundle(backend=backend)
        self.assertEqual(coordinator.claim_protected_owner(), generation)
        self.assertTrue(coordinator.stop())
        self.assertIs(coordinator.status.reason, ObservationLeaseReason.OWNER_CLEANUP_PENDING)
        self.assertEqual(backend.release_calls, 0)
        log.append("owner_cleanup")
        self.assertTrue(coordinator.owner_cleanup_complete(generation, True))
        self.assertEqual(log, ["acquire", "owner_cleanup", "release"])

    def test_missing_cleanup_and_release_callbacks_remain_pending(self) -> None:
        claimed, claimed_backend, _, generation = acquired_bundle()
        self.assertEqual(claimed.claim_protected_owner(), generation)
        self.assertTrue(claimed.stop())
        cleanup_pending = claimed.status
        self.assertEqual(
            cleanup_pending,
            ObservationLeaseStatus(
                ObservationLeaseState.STOPPING,
                ObservationLeaseReason.OWNER_CLEANUP_PENDING,
                True,
            ),
        )
        self.assertEqual(claimed_backend.release_calls, 0)
        self.assertEqual(claimed.status, cleanup_pending)

        unclaimed, release_backend, _, _ = acquired_bundle()
        self.assertTrue(unclaimed.stop())
        release_pending = unclaimed.status
        self.assertEqual(
            release_pending,
            ObservationLeaseStatus(
                ObservationLeaseState.RELEASING,
                ObservationLeaseReason.RELEASE_REQUESTED,
                True,
            ),
        )
        self.assertEqual(release_backend.release_calls, 1)
        self.assertEqual(unclaimed.status, release_pending)

    def test_cleanup_failure_or_malformed_never_releases(self) -> None:
        for succeeded, reason, accepted in (
            (False, ObservationLeaseReason.OWNER_CLEANUP_ERROR, True),
            (0, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, False),
            (1, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, False),
            (ForeignEnum.VALUE, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, False),
            (ForeignIntEnum.VALUE, ObservationLeaseReason.MALFORMED_BACKEND_RESULT, False),
        ):
            with self.subTest(succeeded=succeeded):
                coordinator, backend, _, generation = acquired_bundle()
                self.assertEqual(coordinator.claim_protected_owner(), generation)
                self.assertTrue(coordinator.stop())
                self.assertIs(coordinator.owner_cleanup_complete(generation, succeeded), accepted)  # type: ignore[arg-type]
                self.assertIs(coordinator.status.reason, reason)
                self.assertTrue(coordinator.status.cleanup_pending)
                self.assertEqual(backend.release_calls, 0)

    def test_asynchronous_and_inline_release_success(self) -> None:
        coordinator, backend, _, _ = acquired_bundle()
        self.assertTrue(coordinator.stop())
        self.assertTrue(backend.deliver_release(_ReleaseResult(1, _ReleaseOutcome.RELEASED)))
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(ObservationLeaseState.STOPPED, ObservationLeaseReason.RELEASED, False),
        )

        inline_backend = FakeBackend()
        inline_backend.inline_release = _ReleaseResult(1, _ReleaseOutcome.RELEASED)
        inline, _, _, _ = acquired_bundle(backend=inline_backend)
        self.assertTrue(inline.stop())
        self.assertIs(inline_backend.release_callback_return, True)
        self.assertIs(inline.status.state, ObservationLeaseState.STOPPED)

    def test_release_error_refusal_malformed_return_and_exception(self) -> None:
        cases = (
            (True, None, _ReleaseResult(1, _ReleaseOutcome.ERROR), ObservationLeaseReason.RELEASE_ERROR),
            (False, None, None, ObservationLeaseReason.RELEASE_ERROR),
            (1, None, None, ObservationLeaseReason.MALFORMED_BACKEND_RESULT),
            (True, RuntimeError("private"), None, ObservationLeaseReason.RELEASE_ERROR),
        )
        for returned, error, inline, reason in cases:
            with self.subTest(returned=returned, error=error, inline=inline):
                backend = FakeBackend()
                backend.release_return = returned
                backend.release_error = error
                backend.inline_release = inline
                coordinator, _, _, _ = acquired_bundle(backend=backend)
                self.assertTrue(coordinator.stop())
                self.assertEqual(
                    coordinator.status,
                    ObservationLeaseStatus(ObservationLeaseState.ERROR, reason, True),
                )

    def test_malformed_release_completion_and_missing_callback(self) -> None:
        coordinator, backend, _, _ = acquired_bundle()
        self.assertTrue(coordinator.stop())
        self.assertIs(coordinator.status.state, ObservationLeaseState.RELEASING)
        self.assertTrue(coordinator.status.cleanup_pending)
        self.assertFalse(backend.deliver_release(object()))
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.ERROR,
                ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
                True,
            ),
        )

    def test_duplicate_acquire_cleanup_and_release_callbacks_are_inert(self) -> None:
        coordinator, backend, _, _ = acquired_bundle()
        acquired = coordinator.status
        self.assertFalse(backend.deliver_acquire(_AcquisitionResult(1, _AcquisitionOutcome.BUSY)))
        self.assertEqual(coordinator.status, acquired)
        generation = coordinator.claim_protected_owner()
        self.assertEqual(generation, 1)
        self.assertTrue(coordinator.stop())
        self.assertTrue(coordinator.owner_cleanup_complete(1, True))
        self.assertFalse(coordinator.owner_cleanup_complete(1, True))
        self.assertTrue(backend.deliver_release(_ReleaseResult(1, _ReleaseOutcome.RELEASED)))
        stopped = coordinator.status
        self.assertFalse(backend.deliver_release(_ReleaseResult(1, _ReleaseOutcome.RELEASED)))
        self.assertEqual(coordinator.status, stopped)

    def test_stale_wrong_and_impostor_generations_are_inert(self) -> None:
        coordinator, backend, _ = bundle()
        self.assertTrue(coordinator.request_acquire())
        initial = coordinator.status
        invalid = (
            True, "1", 1.0, ForeignEnum.VALUE, ForeignIntEnum.VALUE, IntSubclass(1),
            0, -1, 2, MAX_GENERATION + 1,
        )
        for generation in invalid:
            with self.subTest(generation=generation):
                self.assertFalse(
                    backend.deliver_acquire(
                        _AcquisitionResult(generation, _AcquisitionOutcome.ACQUIRED)  # type: ignore[arg-type]
                    )
                )
                self.assertEqual(coordinator.status, initial)

        acquired, release_backend, _, _ = acquired_bundle()
        self.assertTrue(acquired.stop())
        releasing = acquired.status
        for generation in invalid:
            with self.subTest(release_generation=generation):
                self.assertFalse(
                    release_backend.deliver_release(
                        _ReleaseResult(generation, _ReleaseOutcome.RELEASED)  # type: ignore[arg-type]
                    )
                )
                self.assertEqual(acquired.status, releasing)

        claimed, _, _, generation = acquired_bundle()
        self.assertEqual(claimed.claim_protected_owner(), generation)
        self.assertTrue(claimed.stop())
        stopping = claimed.status
        for invalid_generation in invalid:
            with self.subTest(cleanup_generation=invalid_generation):
                self.assertFalse(
                    claimed.owner_cleanup_complete(invalid_generation, True)  # type: ignore[arg-type]
                )
                self.assertEqual(claimed.status, stopping)

    def test_maximum_generation_and_overflow(self) -> None:
        coordinator, backend, _ = bundle()
        coordinator._generation = MAX_GENERATION - 1
        self.assertTrue(coordinator.request_acquire())
        self.assertTrue(
            backend.deliver_acquire(
                _AcquisitionResult(MAX_GENERATION, _AcquisitionOutcome.ACQUIRED)
            )
        )
        self.assertEqual(coordinator.claim_protected_owner(), MAX_GENERATION)

        overflow, overflow_backend, _ = bundle()
        overflow._generation = MAX_GENERATION
        self.assertFalse(overflow.request_acquire())
        self.assertEqual(overflow_backend.acquire_calls, 0)
        self.assertEqual(
            overflow.status,
            ObservationLeaseStatus(
                ObservationLeaseState.ERROR,
                ObservationLeaseReason.ACQUIRE_ERROR,
                False,
            ),
        )

        for invalid_counter in (
            True,
            IntSubclass(0),
            ForeignIntEnum.VALUE,
            0.0,
            "0",
            -1,
            MAX_GENERATION + 1,
        ):
            with self.subTest(invalid_counter=invalid_counter):
                invalid, invalid_backend, _ = bundle()
                invalid._generation = invalid_counter  # type: ignore[assignment]
                self.assertFalse(invalid.request_acquire())
                self.assertEqual(invalid_backend.acquire_calls, 0)
                self.assertEqual(
                    invalid.status,
                    ObservationLeaseStatus(
                        ObservationLeaseState.ERROR,
                        ObservationLeaseReason.ACQUIRE_ERROR,
                        False,
                    ),
                )

    def test_malformed_private_record_and_outcome_types(self) -> None:
        for malformed in (
            object(),
            _AcquisitionResult(1, "ACQUIRED"),
            _AcquisitionResult(1, ForeignEnum.VALUE),
            AcquisitionResultSubclass(1, _AcquisitionOutcome.ACQUIRED),
            DuckAcquisitionResult(),
        ):
            coordinator, backend, _ = bundle()
            self.assertTrue(coordinator.request_acquire())
            self.assertFalse(backend.deliver_acquire(malformed))
            self.assertIs(coordinator.status.reason, ObservationLeaseReason.MALFORMED_BACKEND_RESULT)
            self.assertTrue(coordinator.status.cleanup_pending)

        for malformed in (
            _ReleaseResult(1, "RELEASED"),
            _ReleaseResult(1, ForeignEnum.VALUE),
            ReleaseResultSubclass(1, _ReleaseOutcome.RELEASED),
            DuckReleaseResult(),
        ):
            coordinator, backend, _, _ = acquired_bundle()
            self.assertTrue(coordinator.stop())
            self.assertFalse(backend.deliver_release(malformed))
            self.assertIs(
                coordinator.status.reason,
                ObservationLeaseReason.MALFORMED_BACKEND_RESULT,
            )
            self.assertTrue(coordinator.status.cleanup_pending)

    def test_sink_exception_before_and_after_acquisition(self) -> None:
        before_sink = Sink()
        before_sink.raise_on = 1
        before, before_backend, _ = bundle(sink=before_sink)
        self.assertFalse(before.request_acquire())
        self.assertEqual(before_backend.acquire_calls, 0)
        self.assertEqual(
            before.status,
            ObservationLeaseStatus(ObservationLeaseState.ERROR, ObservationLeaseReason.DELIVERY_ERROR, False),
        )

        after_sink = Sink()
        after_sink.raise_on = 2
        after, after_backend, _ = bundle(sink=after_sink)
        self.assertTrue(after.request_acquire())
        self.assertTrue(after_backend.deliver_acquire(_AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)))
        self.assertEqual(after_backend.release_calls, 1)
        self.assertIsNone(after.claim_protected_owner())
        self.assertTrue(after_backend.deliver_release(_ReleaseResult(1, _ReleaseOutcome.RELEASED)))
        self.assertEqual(
            after.status,
            ObservationLeaseStatus(ObservationLeaseState.ERROR, ObservationLeaseReason.DELIVERY_ERROR, False),
        )

    def test_sink_exception_after_owner_claim_preserves_cleanup_barrier(self) -> None:
        sink = Sink()
        coordinator, backend, _ = bundle(sink=sink)
        claimed: list[int] = []

        def action(status: ObservationLeaseStatus) -> None:
            if status.state is ObservationLeaseState.ACQUIRED:
                generation = coordinator.claim_protected_owner()
                self.assertIs(type(generation), int)
                claimed.append(generation)  # type: ignore[arg-type]

        sink.action = action
        sink.raise_on = 2
        self.assertTrue(coordinator.request_acquire())
        self.assertTrue(
            backend.deliver_acquire(
                _AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)
            )
        )
        self.assertEqual(claimed, [1])
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.STOPPING,
                ObservationLeaseReason.DELIVERY_ERROR,
                True,
            ),
        )
        self.assertEqual(backend.release_calls, 0)
        self.assertTrue(coordinator.owner_cleanup_complete(1, True))
        self.assertEqual(backend.release_calls, 1)

    def test_sink_exception_during_release_does_not_duplicate_cleanup(self) -> None:
        sink = Sink()
        coordinator, backend, _ = bundle(sink=sink)
        self.assertTrue(coordinator.request_acquire())
        self.assertTrue(
            backend.deliver_acquire(
                _AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)
            )
        )
        sink.raise_on = len(sink.items) + 1
        self.assertTrue(coordinator.stop())
        self.assertEqual(backend.release_calls, 1)
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.RELEASING,
                ObservationLeaseReason.DELIVERY_ERROR,
                True,
            ),
        )
        self.assertTrue(
            backend.deliver_release(_ReleaseResult(1, _ReleaseOutcome.RELEASED))
        )
        self.assertEqual(backend.release_calls, 1)
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.ERROR,
                ObservationLeaseReason.DELIVERY_ERROR,
                False,
            ),
        )

    def test_same_thread_reentrant_stop_before_backend_call(self) -> None:
        sink = Sink()
        coordinator, backend, _ = bundle(sink=sink)

        def action(status: ObservationLeaseStatus) -> None:
            if status.state is ObservationLeaseState.ACQUIRING:
                self.assertTrue(coordinator.stop())

        sink.action = action
        self.assertFalse(coordinator.request_acquire())
        self.assertEqual(backend.acquire_calls, 0)
        self.assertIs(coordinator.status.state, ObservationLeaseState.STOPPED)

    def test_reentrant_claim_stop_and_cleanup(self) -> None:
        log: list[str] = []
        backend = FakeBackend(log)
        sink = Sink()
        coordinator, _, _ = bundle(backend=backend, sink=sink)

        def action(status: ObservationLeaseStatus) -> None:
            if status.state is ObservationLeaseState.ACQUIRED:
                generation = coordinator.claim_protected_owner()
                self.assertEqual(generation, 1)
                self.assertTrue(coordinator.stop())
                log.append("owner_cleanup")
                self.assertTrue(coordinator.owner_cleanup_complete(generation, True))  # type: ignore[arg-type]

        sink.action = action
        self.assertTrue(coordinator.request_acquire())
        self.assertTrue(backend.deliver_acquire(_AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)))
        self.assertEqual(log, ["acquire", "owner_cleanup", "release"])
        self.assertIs(coordinator.status.state, ObservationLeaseState.RELEASING)

    def test_acquisition_and_release_use_the_same_control_context(self) -> None:
        coordinator, backend, _, _ = acquired_bundle()
        self.assertTrue(coordinator.stop())
        self.assertIs(backend.acquire_context, current_thread())
        self.assertIs(backend.release_context, backend.acquire_context)
        self.assertEqual(backend.acquire_generations, [1])
        self.assertEqual(backend.release_generations, [1])

    def test_cross_thread_current_callback_fails_closed_without_release(self) -> None:
        coordinator, backend, _ = bundle()
        self.assertTrue(coordinator.request_acquire())
        result = call_on_other_thread(
            lambda: backend.deliver_acquire(
                _AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)
            )
        )
        self.assertIs(result, False)
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.ERROR,
                ObservationLeaseReason.CONTROL_CONTEXT_ERROR,
                True,
            ),
        )
        self.assertEqual(backend.release_calls, 0)

    def test_cross_thread_release_callback_is_backend_owned(self) -> None:
        coordinator, backend, _, _ = acquired_bundle()
        self.assertTrue(coordinator.stop())
        self.assertEqual(backend.release_calls, 1)
        result = call_on_other_thread(
            lambda: backend.deliver_release(
                _ReleaseResult(1, _ReleaseOutcome.RELEASED)
            )
        )
        self.assertIs(result, False)
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(
                ObservationLeaseState.ERROR,
                ObservationLeaseReason.CONTROL_CONTEXT_ERROR,
                True,
            ),
        )
        self.assertEqual(backend.release_calls, 1)

    def test_wrong_thread_public_calls_preserve_correct_thread_cleanup(self) -> None:
        acquiring, acquiring_backend, _ = bundle()
        self.assertTrue(acquiring.request_acquire())
        self.assertIs(call_on_other_thread(acquiring.stop), False)
        self.assertEqual(acquiring_backend.release_calls, 0)
        self.assertTrue(
            acquiring_backend.deliver_acquire(
                _AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)
            )
        )
        self.assertIs(acquiring.status.state, ObservationLeaseState.RELEASING)
        self.assertEqual(acquiring_backend.release_calls, 1)

        unclaimed, unclaimed_backend, _, _ = acquired_bundle()
        self.assertIs(
            call_on_other_thread(unclaimed.claim_protected_owner),
            None,
        )
        self.assertIsNone(unclaimed.claim_protected_owner())
        self.assertIs(call_on_other_thread(unclaimed.stop), False)
        self.assertEqual(unclaimed_backend.release_calls, 0)
        self.assertTrue(unclaimed.stop())
        self.assertEqual(unclaimed_backend.release_calls, 1)

        claimed, claimed_backend, _, generation = acquired_bundle()
        self.assertEqual(claimed.claim_protected_owner(), generation)
        self.assertTrue(claimed.stop())
        cleanup_pending = claimed.status
        self.assertIs(
            call_on_other_thread(
                lambda: claimed.owner_cleanup_complete(generation, True)
            ),
            False,
        )
        self.assertEqual(claimed.status, cleanup_pending)
        self.assertEqual(claimed_backend.release_calls, 0)
        self.assertTrue(claimed.owner_cleanup_complete(generation, True))
        self.assertEqual(claimed_backend.release_calls, 1)

    def test_repeated_stop_in_active_and_terminal_states(self) -> None:
        not_requested, _, _ = bundle()
        self.assertTrue(not_requested.stop())
        self.assertFalse(not_requested.stop())

        acquiring, _, _ = bundle()
        self.assertTrue(acquiring.request_acquire())
        self.assertTrue(acquiring.stop())
        status = acquiring.status
        self.assertFalse(acquiring.stop())
        self.assertEqual(acquiring.status, status)

        acquired, backend, _, _ = acquired_bundle()
        self.assertTrue(acquired.stop())
        status = acquired.status
        self.assertFalse(acquired.stop())
        self.assertEqual(acquired.status, status)
        self.assertEqual(backend.release_calls, 1)

        refused, refused_backend, _ = bundle()
        self.assertTrue(refused.request_acquire())
        self.assertTrue(refused_backend.deliver_acquire(_AcquisitionResult(1, _AcquisitionOutcome.BUSY)))
        status = refused.status
        self.assertFalse(refused.stop())
        self.assertEqual(refused.status, status)

        claimed, _, _, generation = acquired_bundle()
        self.assertEqual(claimed.claim_protected_owner(), generation)
        self.assertTrue(claimed.stop())
        self.assertIs(claimed.status.state, ObservationLeaseState.STOPPING)
        status = claimed.status
        self.assertFalse(claimed.stop())
        self.assertEqual(claimed.status, status)

        errored_backend = FakeBackend()
        errored_backend.acquire_error = RuntimeError("private")
        errored, _, _ = bundle(backend=errored_backend)
        self.assertFalse(errored.request_acquire())
        status = errored.status
        self.assertFalse(errored.stop())
        self.assertEqual(errored.status, status)

    def test_every_terminal_state_is_immutable_for_every_entrypoint(self) -> None:
        stopped, stopped_backend, _, _ = acquired_bundle()
        self.assertTrue(stopped.stop())
        self.assertTrue(
            stopped_backend.deliver_release(
                _ReleaseResult(1, _ReleaseOutcome.RELEASED)
            )
        )

        refused, refused_backend, _ = bundle()
        self.assertTrue(refused.request_acquire())
        self.assertTrue(
            refused_backend.deliver_acquire(
                _AcquisitionResult(1, _AcquisitionOutcome.BUSY)
            )
        )

        errored, errored_backend, _ = bundle()
        self.assertTrue(errored.request_acquire())
        self.assertTrue(
            errored_backend.deliver_acquire(
                _AcquisitionResult(1, _AcquisitionOutcome.ERROR)
            )
        )

        for coordinator, backend in (
            (stopped, stopped_backend),
            (refused, refused_backend),
            (errored, errored_backend),
        ):
            with self.subTest(state=coordinator.status.state):
                terminal = coordinator.status
                calls = (backend.acquire_calls, backend.release_calls)
                self.assertFalse(coordinator.request_acquire())
                self.assertIsNone(coordinator.claim_protected_owner())
                self.assertFalse(coordinator.stop())
                self.assertFalse(coordinator.owner_cleanup_complete(1, True))
                self.assertFalse(
                    coordinator._acquisition_callback(
                        _AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)
                    )
                )
                self.assertFalse(
                    coordinator._release_callback(
                        _ReleaseResult(1, _ReleaseOutcome.RELEASED)
                    )
                )
                self.assertEqual(coordinator.status, terminal)
                self.assertEqual(
                    (backend.acquire_calls, backend.release_calls),
                    calls,
                )

    def test_completed_release_is_not_rewritten_by_sink_failure(self) -> None:
        sink = Sink()
        coordinator, backend, _ = bundle(sink=sink)
        self.assertTrue(coordinator.request_acquire())
        self.assertTrue(backend.deliver_acquire(_AcquisitionResult(1, _AcquisitionOutcome.ACQUIRED)))
        self.assertTrue(coordinator.stop())
        sink.raise_on = len(sink.items) + 1
        self.assertTrue(backend.deliver_release(_ReleaseResult(1, _ReleaseOutcome.RELEASED)))
        self.assertEqual(
            coordinator.status,
            ObservationLeaseStatus(ObservationLeaseState.STOPPED, ObservationLeaseReason.RELEASED, False),
        )


class ObservationLeaseIsolationTests(unittest.TestCase):
    def test_source_has_no_prohibited_imports_or_behavior(self) -> None:
        path = ROOT / "src" / "dragonsword_accessibility" / "services" / "observation_lease.py"
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        imports = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            (node.module or "")
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        prohibited_import_parts = {
            "ctypes", "PySide6", "app", "engine", "input", "memory",
            "target_lock", "target_lock_monitor", "windows_coordination",
        }
        for imported in imports:
            self.assertFalse(any(part in imported for part in prohibited_import_parts), imported)
        self.assertEqual(
            imports,
            {
                "__future__",
                "collections.abc",
                "dataclasses",
                "enum",
                "threading",
                "typing",
                "dragonsword_accessibility.models",
            },
        )
        prohibited_names = {
            "CreateMutex", "CreateMutexW", "ReleaseMutex", "WaitForSingleObject",
            "OpenProcess", "ReadProcessMemory", "WriteProcessMemory", "QTimer",
            "QThread", "ThreadPoolExecutor", "sleep",
        }
        for name in prohibited_names:
            self.assertNotIn(name, text)
        calls = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertTrue({"RLock", "get_ident"}.issubset(calls))
        self.assertTrue({"Thread", "Timer", "sleep"}.isdisjoint(calls))

    def test_private_application_owner_is_sole_production_coordinator_owner(self) -> None:
        references: list[Path] = []
        for path in (ROOT / "src" / "dragonsword_accessibility").rglob("*.py"):
            if path.name in {
                "observation_lease.py",
                "windows_observation_lease.py",
            }:
                continue
            text = path.read_text(encoding="utf-8")
            if (
                "observation_lease" in text
                or "ObservationLeaseCoordinator" in text
                or "WindowsObservationLeaseBackend" in text
            ):
                references.append(path)
        self.assertEqual(
            references,
            [ROOT / "src" / "dragonsword_accessibility" / "app.py"],
        )

    def test_only_application_owner_and_p3a_use_private_p2_protocol(self) -> None:
        references: list[Path] = []
        for path in (ROOT / "src" / "dragonsword_accessibility").rglob("*.py"):
            if path.name == "observation_lease.py":
                continue
            text = path.read_text(encoding="utf-8")
            if "services.observation_lease" in text:
                references.append(path.relative_to(ROOT))
        self.assertEqual(
            references,
            [
                Path("src/dragonsword_accessibility/app.py"),
                Path(
                    "src/dragonsword_accessibility/services/"
                    "windows_observation_lease.py"
                )
            ],
        )

    def test_plain_build_engine_has_no_lease_dependency(self) -> None:
        from dragonsword_accessibility.app import build_engine

        signature = inspect.signature(build_engine)
        self.assertFalse(
            {"observation_lease", "lease_backend", "lease_sink"}
            & set(signature.parameters)
        )
        engine = build_engine()
        snapshot = engine.snapshot()
        self.assertFalse(snapshot.memory.connected)
        self.assertFalse(snapshot.input_available)
        self.assertEqual(snapshot.allowed_inputs, ())


if __name__ == "__main__":
    unittest.main()
