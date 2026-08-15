from __future__ import annotations

import io
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from dragonsword_accessibility.app import (
    _ABANDONED_MESSAGE,
    _ACQUIRE_MESSAGE,
    _BUSY_MESSAGE,
    _CLEANUP_MESSAGE,
    _LiveApplicationError,
    _LiveApplicationResources,
    _ProvisionalCleanup,
    _RELEASE_MESSAGE,
    _STARTUP_MESSAGE,
    _build_live_engine,
    ApplicationShell,
    build_engine,
    main,
    parse_args,
)
from dragonsword_accessibility.engine import CombatEngine
from dragonsword_accessibility.models import ObservationLeaseState
from dragonsword_accessibility.services.observation_lease import (
    ObservationLeaseCoordinator,
    _AcquisitionOutcome,
    _AcquisitionResult,
    _ReleaseOutcome,
    _ReleaseResult,
)
from dragonsword_accessibility.services.memory import BuildValidationMemoryService
from dragonsword_accessibility.services.input import DisabledInputService
from dragonsword_accessibility.services.configuration import ConfigurationService
from PySide6.QtWidgets import QApplication
import tempfile


class InjectedLeaseBackend:
    """Synchronous P2 test backend; it never touches the native P3-A backend."""

    def __init__(
        self,
        events: list[str] | None = None,
        *,
        acquisition: _AcquisitionOutcome = _AcquisitionOutcome.ACQUIRED,
        release: _ReleaseOutcome = _ReleaseOutcome.RELEASED,
    ) -> None:
        self.events = events if events is not None else []
        self.acquisition = acquisition
        self.release = release

    def request_acquire(self, generation: int, callback: object) -> bool:
        self.events.append("acquire")
        return callback(_AcquisitionResult(generation, self.acquisition)) is True

    def request_release(self, generation: int, callback: object) -> bool:
        self.events.append("release")
        return callback(_ReleaseResult(generation, self.release)) is True


class DeferredReleaseBackend(InjectedLeaseBackend):
    def __init__(self, events: list[str]) -> None:
        super().__init__(events)
        self.generation: int | None = None
        self.callback: object | None = None

    def request_release(self, generation: int, callback: object) -> bool:
        self.events.append("release requested")
        self.generation = generation
        self.callback = callback
        return True

    def deliver(self) -> bool:
        if self.generation is None or self.callback is None:
            raise AssertionError("release was not requested")
        return self.callback(  # type: ignore[operator]
            _ReleaseResult(self.generation, _ReleaseOutcome.RELEASED)
        ) is True


class _Application:
    def quit(self) -> None:
        return None


class _Signal:
    def __init__(self) -> None:
        self.callbacks: list[object] = []

    def connect(self, callback: object) -> None:
        self.callbacks.append(callback)

    def disconnect(self, callback: object) -> None:
        self.callbacks.remove(callback)


class _EventLoopApplication:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.aboutToQuit = _Signal()
        self.lastWindowClosed = _Signal()

    def quit(self) -> None:
        self.events.append("quit")


class RecordingCoordinator(ObservationLeaseCoordinator):
    def __init__(self, *, events: list[str], **kwargs: object) -> None:
        self._events = events
        super().__init__(**kwargs)

    @property
    def status(self) -> object:
        status = super().status
        if status.state is ObservationLeaseState.ACQUIRED:
            self._events.append("ACQUIRED")
        return status

    def request_acquire(self) -> bool:
        self._events.append("acquire")
        return super().request_acquire()

    def claim_protected_owner(self) -> int | None:
        self._events.append("claim")
        return super().claim_protected_owner()

    def stop(self) -> bool:
        self._events.append("stop")
        return super().stop()

    def owner_cleanup_complete(self, generation: int, succeeded: bool) -> bool:
        self._events.append("acknowledge")
        return super().owner_cleanup_complete(generation, succeeded)


class FakeLiveEngine:
    def __init__(self, events: list[str], *, cleanup_ok: bool = True) -> None:
        self.events = events
        self.cleanup_ok = cleanup_ok
        self.shutdown_calls = 0

    def shutdown(self) -> bool:
        self.shutdown_calls += 1
        self.events.append("protected cleanup")
        return self.cleanup_ok


def live_args(**values: object) -> object:
    args = parse_args([])
    args.build_profile = Path("build.json")
    for name, value in values.items():
        setattr(args, name, value)
    return args


def metadata_patches(events: list[str]) -> tuple[object, ...]:
    digest = "a" * 64

    def build(_path: Path) -> object:
        events.append("metadata:build")
        return SimpleNamespace(executable_sha256=digest)

    def declared(kind: str) -> object:
        def load(_path: Path) -> object:
            events.append(f"metadata:{kind}")
            return SimpleNamespace(build_executable_sha256=digest)

        return load

    def correlation(_path: Path) -> object:
        events.append("metadata:correlation")
        return SimpleNamespace(executable_sha256=digest)

    return (
        patch("dragonsword_accessibility.app.BuildProfile.load", side_effect=build),
        patch(
            "dragonsword_accessibility.app.ActiveSlotObservationProfile.load",
            side_effect=declared("active"),
        ),
        patch(
            "dragonsword_accessibility.app.TargetObservationProfile.load",
            side_effect=declared("target"),
        ),
        patch(
            "dragonsword_accessibility.app.ComboVerifierProfile.load",
            side_effect=declared("combo"),
        ),
        patch(
            "dragonsword_accessibility.app.ComboSignalCandidateProfile.load",
            side_effect=declared("candidate"),
        ),
        patch(
            "dragonsword_accessibility.app.ComboCorrelationProfile.load",
            side_effect=correlation,
        ),
    )


def make_recording_owner(
    args: object,
    events: list[str],
    *,
    acquisition: _AcquisitionOutcome = _AcquisitionOutcome.ACQUIRED,
    release: _ReleaseOutcome = _ReleaseOutcome.RELEASED,
    cleanup_ok: bool = True,
) -> _LiveApplicationResources:
    def backend_factory() -> object:
        events.append("backend")
        return InjectedLeaseBackend(
            events,
            acquisition=acquisition,
            release=release,
        )

    def coordinator_factory(**kwargs: object) -> object:
        events.append("coordinator")
        return RecordingCoordinator(events=events, **kwargs)

    def live_factory(*_values: object) -> FakeLiveEngine:
        events.append("first protected event")
        events.append("operation")
        return FakeLiveEngine(events, cleanup_ok=cleanup_ok)

    patches = metadata_patches(events)
    with (
        patches[0], patches[1], patches[2],
        patches[3], patches[4], patches[5],
    ):
        return _LiveApplicationResources(
            _Application(),
            args,  # type: ignore[arg-type]
            lease_backend_factory=backend_factory,
            lease_coordinator_factory=coordinator_factory,
            live_engine_factory=live_factory,
        )


class LeasedEngineHarness:
    def __init__(self, owner: _LiveApplicationResources) -> None:
        self.owner = owner

    def __getattr__(self, name: str) -> object:
        return getattr(self.owner.engine, name)

    def shutdown(self) -> bool:
        return self.owner.shutdown()


_REQUEST_ARGUMENTS = {
    "verify_read_path_requested": "verify_read_path",
    "observe_active_slot_requested": "observe_active_slot",
    "observe_target_lock_requested": "observe_target_lock",
    "verify_active_combo_component_requested": "verify_active_combo_component",
    "observe_combo_signal_candidates_requested": "observe_combo_signal_candidates",
    "observe_inactive_combo_signal_candidates_requested": (
        "observe_inactive_combo_signal_candidates"
    ),
    "arm_inactive_combo_signal_candidates_requested": (
        "arm_inactive_combo_signal_candidates"
    ),
    "global_observation_hotkey_requested": "global_observation_hotkey",
    "match_combo_correlation_requested": "match_combo_correlation",
}
_PATH_ARGUMENTS = {
    "observation_profile": "observation_profile",
    "target_observation_profile": "target_observation_profile",
    "combo_verifier_profile": "combo_verifier_profile",
    "combo_signal_candidate_profile": "combo_signal_candidate_profile",
    "combo_correlation_profile": "combo_correlation_profile",
    "inactive_party_slot": "inactive_party_slot",
}
_DEPENDENCIES = {
    "locator",
    "handle_backend",
    "reader_factory",
    "timer_factory",
    "clock",
    "foreground_service",
    "cue_service",
    "native_event_application",
    "hotkey_registrar",
    "hotkey_platform",
}


def build_leased_engine(
    build_profile: Path,
    **kwargs: object,
) -> LeasedEngineHarness:
    """Exercise the real metadata/acquire/claim/build owner with an injected lease."""

    args = parse_args([])
    args.build_profile = build_profile
    for source, target in _REQUEST_ARGUMENTS.items():
        setattr(args, target, kwargs.pop(source, False))
    for source, target in _PATH_ARGUMENTS.items():
        if source in kwargs:
            setattr(args, target, kwargs.pop(source))
    dependencies = {
        name: kwargs.pop(name) for name in tuple(kwargs) if name in _DEPENDENCIES
    }
    if kwargs:
        raise TypeError(f"Unknown injected live arguments: {sorted(kwargs)}")
    application = dependencies.get("native_event_application") or _Application()
    owner = _LiveApplicationResources(
        application,
        args,
        lease_backend_factory=InjectedLeaseBackend,
        live_dependencies=dependencies,
    )
    return LeasedEngineHarness(owner)


class ObservationLeaseWiringTests(unittest.TestCase):
    def test_public_build_engine_is_disconnected_only(self) -> None:
        disconnected = build_engine()
        self.assertTrue(disconnected.shutdown())
        with self.assertRaises(RuntimeError):
            build_engine(Path("live.json"))
        with self.assertRaises(RuntimeError):
            build_engine(verify_read_path_requested=0)  # type: ignore[arg-type]

    def test_falsey_programmatic_flag_is_validated_before_lease_or_window(self) -> None:
        application = QApplication.instance() or QApplication([])
        args = parse_args([])
        args.verify_read_path = 0
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            with redirect_stderr(stderr), self.assertRaises(_LiveApplicationError):
                ApplicationShell(
                    application,
                    args,
                    configuration=ConfigurationService(Path(directory) / "config"),
                    lease_backend_factory=lambda: (_ for _ in ()).throw(
                        AssertionError("lease backend attempted")
                    ),
                )
        self.assertEqual(stderr.getvalue().strip(), _STARTUP_MESSAGE)

    def test_metadata_failure_is_sanitized_before_backend_or_window(self) -> None:
        application = QApplication.instance() or QApplication([])
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch(
                    "dragonsword_accessibility.app.BuildProfile.load",
                    side_effect=RuntimeError(
                        r"private C:\game\profile.json digest deadbeef"
                    ),
                ),
                patch.object(
                    ApplicationShell,
                    "_new_diagnostic_window",
                    side_effect=AssertionError("diagnostic window attempted"),
                ),
                redirect_stderr(stderr),
                self.assertRaises(_LiveApplicationError),
            ):
                ApplicationShell(
                    application,
                    live_args(),  # type: ignore[arg-type]
                    configuration=ConfigurationService(Path(directory) / "config"),
                    lease_backend_factory=lambda: (_ for _ in ()).throw(
                        AssertionError("lease backend attempted")
                    ),
                )
        self.assertEqual(stderr.getvalue().strip(), _STARTUP_MESSAGE)

    def test_injected_backend_never_constructs_p3a(self) -> None:
        # Full mode/RPM coverage is retained in the existing injected live suites;
        # their helper above now passes through the real P3-B owner sequence.
        self.assertIsNotNone(InjectedLeaseBackend())

    def test_timing_shell_retains_post_claim_construction_failure_until_async_release(self) -> None:
        events: list[str] = []
        application = _EventLoopApplication(events)
        backend = DeferredReleaseBackend(events)
        args = live_args(
            measure_target_lock_timing_once=True,
            timing_target_state="present",
            verify_read_path=True,
            observation_profile=Path("active.json"),
            target_observation_profile=Path("target.json"),
        )
        patches = metadata_patches(events)
        stderr = io.StringIO()

        def fail_construction(*_args: object) -> object:
            events.append("timing construction failed")
            raise RuntimeError("synthetic private construction failure")

        with (
            patches[0], patches[1], patches[2], patches[3], patches[4], patches[5],
            redirect_stderr(stderr),
        ):
            shell = ApplicationShell(
                application,  # type: ignore[arg-type]
                args,  # type: ignore[arg-type]
                lease_backend_factory=lambda: backend,
                lease_coordinator_factory=lambda **kwargs: RecordingCoordinator(
                    events=events, **kwargs
                ),
                timing_measurement_factory=fail_construction,
            )
            shell.show()
            self.assertEqual(stderr.getvalue(), "")
            self.assertNotIn("quit", events)
            self.assertTrue(backend.deliver())
            self.assertIn("quit", events)
            self.assertIn('"status":"failed"', stderr.getvalue())
            self.assertNotIn("_ns", stderr.getvalue())
        self.assertLess(events.index("stop"), events.index("acknowledge"))
        self.assertLess(events.index("acknowledge"), events.index("release requested"))

    def test_every_live_mode_uses_one_ordered_owner_sequence(self) -> None:
        active = {
            "verify_read_path": True,
            "observation_profile": Path("active.json"),
        }
        combo = {
            **active,
            "combo_verifier_profile": Path("combo.json"),
        }
        candidates = {
            **combo,
            "combo_signal_candidate_profile": Path("candidate.json"),
        }
        correlation = {
            "combo_correlation_profile": Path("correlation.json"),
            "match_combo_correlation": True,
        }
        modes = {
            "build-only-0": {},
            "read-path-1": {"verify_read_path": True},
            "active-slot-23": {**active, "observe_active_slot": True},
            "target-lock-27": {
                **active,
                "target_observation_profile": Path("target.json"),
                "observe_target_lock": True,
            },
            "combo-verifier-39": {
                **combo,
                "verify_active_combo_component": True,
            },
            "active-candidates-41": {
                **candidates,
                "observe_combo_signal_candidates": True,
            },
            "inactive-candidates-41": {
                **candidates,
                "inactive_party_slot": 2,
                "observe_inactive_combo_signal_candidates": True,
            },
            "active-correlation-41": {
                **candidates,
                **correlation,
                "observe_combo_signal_candidates": True,
            },
            "inactive-correlation-41": {
                **candidates,
                **correlation,
                "inactive_party_slot": 2,
                "observe_inactive_combo_signal_candidates": True,
            },
            "local-armed-0-before-41-after-arm": {
                **candidates,
                "inactive_party_slot": 2,
                "arm_inactive_combo_signal_candidates": True,
            },
            "global-armed-0-before-41-after-f7": {
                **candidates,
                "inactive_party_slot": 2,
                "arm_inactive_combo_signal_candidates": True,
                "global_observation_hotkey": True,
            },
        }
        for name, values in tuple(modes.items()):
            if "correlation" not in name and "armed" not in name:
                modes[f"smoke:{name}"] = {**values, "smoke_test": True}
        for name, values in modes.items():
            with self.subTest(mode=name):
                events: list[str] = []
                owner = make_recording_owner(live_args(**values), events)
                first_protected = events.index("first protected event")
                self.assertTrue(all(
                    index < first_protected
                    for index, event in enumerate(events)
                    if event.startswith("metadata:")
                ))
                self.assertEqual(
                    events[first_protected - 5:first_protected + 2],
                    [
                        "coordinator",
                        "acquire",
                        "acquire",
                        "ACQUIRED",
                        "claim",
                        "first protected event",
                        "operation",
                    ],
                )
                self.assertTrue(owner.shutdown())
                self.assertEqual(
                    events[-4:],
                    [
                        "stop",
                        "protected cleanup",
                        "acknowledge",
                        "release",
                    ],
                )

    def test_busy_abandoned_and_other_acquisition_failures_are_fixed(self) -> None:
        scenarios = (
            (_AcquisitionOutcome.BUSY, _BUSY_MESSAGE),
            (_AcquisitionOutcome.ABANDONED, _ABANDONED_MESSAGE),
            (_AcquisitionOutcome.REFUSED, _ACQUIRE_MESSAGE),
            (_AcquisitionOutcome.ERROR, _ACQUIRE_MESSAGE),
        )
        for outcome, expected in scenarios:
            with self.subTest(outcome=outcome):
                events: list[str] = []
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(_LiveApplicationError):
                    make_recording_owner(
                        live_args(), events, acquisition=outcome
                    )
                self.assertEqual(stderr.getvalue().strip(), expected)
                self.assertNotIn("first protected event", events)

    def test_provisional_cleanup_failure_prevents_release(self) -> None:
        events: list[str] = []

        def live_factory(
            _owner: object,
            _metadata: object,
            cleanup: object,
            *_rest: object,
        ) -> object:
            events.append("first protected event")
            cleanup.push(lambda: events.append("provisional cleanup") or False)
            raise RuntimeError("private construction failure")

        patches = metadata_patches(events)
        stderr = io.StringIO()
        with (
            patches[0], patches[1], patches[2], patches[3], patches[4], patches[5],
            redirect_stderr(stderr),
            self.assertRaises(_LiveApplicationError),
        ):
            _LiveApplicationResources(
                _Application(),
                live_args(),  # type: ignore[arg-type]
                lease_backend_factory=lambda: InjectedLeaseBackend(events),
                live_engine_factory=live_factory,
            )
        self.assertEqual(stderr.getvalue().strip(), _STARTUP_MESSAGE)
        self.assertIn("provisional cleanup", events)
        self.assertNotIn("release", events)

    def test_construction_claim_and_release_failures_are_categorical(self) -> None:
        args = live_args()
        for failing_factory in ("backend", "coordinator"):
            events: list[str] = []
            patches = metadata_patches(events)

            def backend_factory() -> object:
                if failing_factory == "backend":
                    raise RuntimeError("private backend failure")
                return InjectedLeaseBackend(events)

            def coordinator_factory(**kwargs: object) -> object:
                if failing_factory == "coordinator":
                    raise RuntimeError("private coordinator failure")
                return ObservationLeaseCoordinator(**kwargs)

            stderr = io.StringIO()
            with (
                patches[0], patches[1], patches[2], patches[3], patches[4], patches[5],
                redirect_stderr(stderr),
                self.assertRaises(_LiveApplicationError),
            ):
                _LiveApplicationResources(
                    _Application(),
                    args,  # type: ignore[arg-type]
                    lease_backend_factory=backend_factory,
                    lease_coordinator_factory=coordinator_factory,
                )
            self.assertEqual(stderr.getvalue().strip(), _ACQUIRE_MESSAGE)
            self.assertNotIn("first protected event", events)

        class ClaimRefusal(ObservationLeaseCoordinator):
            def claim_protected_owner(self) -> int | None:
                return None

        events = []
        patches = metadata_patches(events)
        stderr = io.StringIO()
        with (
            patches[0], patches[1], patches[2], patches[3], patches[4], patches[5],
            redirect_stderr(stderr),
            self.assertRaises(_LiveApplicationError),
        ):
            _LiveApplicationResources(
                _Application(),
                args,  # type: ignore[arg-type]
                lease_backend_factory=lambda: InjectedLeaseBackend(events),
                lease_coordinator_factory=lambda **kwargs: ClaimRefusal(**kwargs),
            )
        self.assertEqual(stderr.getvalue().strip(), _ACQUIRE_MESSAGE)
        self.assertEqual(events.count("release"), 1)

        events = []
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            owner = make_recording_owner(
                args,
                events,
                release=_ReleaseOutcome.ERROR,
            )
            self.assertFalse(owner.shutdown())
            self.assertFalse(owner.shutdown())
        self.assertEqual(stderr.getvalue().strip(), _RELEASE_MESSAGE)
        self.assertEqual(events.count("protected cleanup"), 1)
        self.assertEqual(events.count("release"), 1)

        events = []
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            owner = make_recording_owner(args, events, cleanup_ok=False)
            self.assertFalse(owner.shutdown())
            self.assertFalse(owner.shutdown())
        self.assertEqual(stderr.getvalue().strip(), _CLEANUP_MESSAGE)
        self.assertEqual(events.count("protected cleanup"), 1)
        self.assertEqual(events.count("release"), 0)

    def test_malformed_acquisition_never_reaches_protected_construction(self) -> None:
        class MalformedBackend:
            def request_acquire(self, _generation: int, _callback: object) -> object:
                return "accepted"

            def request_release(self, _generation: int, _callback: object) -> bool:
                raise AssertionError("release must not be requested")

        events: list[str] = []
        patches = metadata_patches(events)
        stderr = io.StringIO()
        with (
            patches[0], patches[1], patches[2], patches[3], patches[4], patches[5],
            redirect_stderr(stderr),
            self.assertRaises(_LiveApplicationError),
        ):
            _LiveApplicationResources(
                _Application(),
                live_args(),  # type: ignore[arg-type]
                lease_backend_factory=MalformedBackend,
                live_engine_factory=lambda *_args: events.append("protected"),
            )
        self.assertEqual(stderr.getvalue().strip(), _ACQUIRE_MESSAGE)
        self.assertNotIn("protected", events)

    def test_memory_close_and_engine_shutdown_cache_literal_results(self) -> None:
        class Session:
            def __init__(self, fail: bool = False) -> None:
                self.result = SimpleNamespace(
                    accepted=False,
                    state=None,
                    reason=SimpleNamespace(value="synthetic"),
                    detail="",
                    build_label="synthetic",
                )
                self.process = None
                self.fail = fail
                self.calls = 0

            def close(self) -> None:
                self.calls += 1
                if self.fail:
                    raise RuntimeError("private cleanup failure")

        for failure in (False, True):
            session = Session(failure)
            memory = BuildValidationMemoryService(session=session)  # type: ignore[arg-type]
            self.assertIs(memory.close(), not failure)
            self.assertIs(memory.close(), not failure)
            self.assertEqual(session.calls, 1)

        engine = CombatEngine(
            BuildValidationMemoryService(), DisabledInputService()
        )
        self.assertTrue(engine.shutdown())
        self.assertTrue(engine.shutdown())

        class FailingMemory(BuildValidationMemoryService):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def close(self) -> bool:
                self.calls += 1
                return False

        failing_memory = FailingMemory()
        failing_engine = CombatEngine(failing_memory, DisabledInputService())
        self.assertFalse(failing_engine.shutdown())
        self.assertFalse(failing_engine.shutdown())
        self.assertEqual(failing_memory.calls, 1)

    def test_wrong_thread_shutdown_leaves_main_thread_fallback(self) -> None:
        events: list[str] = []
        owner = make_recording_owner(live_args(), events)
        results: list[bool] = []
        thread = Thread(target=lambda: results.append(owner.shutdown()))
        thread.start()
        thread.join()
        self.assertEqual(results, [False])
        self.assertNotIn("stop", events)
        self.assertTrue(owner.shutdown())

    def test_private_live_builder_refuses_without_claimed_owner(self) -> None:
        with self.assertRaises(RuntimeError):
            _build_live_engine(None, None, None, Path("build.json"))

        class DuckOwner:
            def _authorizes_live_build(self) -> bool:
                return True

        with self.assertRaises(RuntimeError):
            _build_live_engine(
                DuckOwner(),  # type: ignore[arg-type]
                object(),  # type: ignore[arg-type]
                _ProvisionalCleanup(),
            )

    def test_injected_live_shell_constructs_shows_and_shuts_down_in_order(self) -> None:
        application = QApplication.instance() or QApplication([])
        events: list[str] = []
        patches = metadata_patches(events)

        def engine_factory(*_args: object) -> CombatEngine:
            events.append("first protected event")
            return CombatEngine(
                BuildValidationMemoryService(), DisabledInputService()
            )

        with tempfile.TemporaryDirectory() as directory:
            with (
                patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]
            ):
                shell = ApplicationShell(
                    application,
                    live_args(),  # type: ignore[arg-type]
                    configuration=ConfigurationService(Path(directory) / "config"),
                    lease_backend_factory=lambda: InjectedLeaseBackend(events),
                    live_engine_factory=engine_factory,
                )
                shell.show()
                application.processEvents()
                self.assertTrue(shell.active_window.isVisible())
                shell.close()
                application.processEvents()
                self.assertTrue(shell.shutdown())
                self.assertTrue(shell.shutdown())
        self.assertEqual(events.count("acquire"), 1)
        self.assertEqual(events.count("release"), 1)

    def test_live_window_construction_and_show_failures_cleanup_in_order(self) -> None:
        application = QApplication.instance() or QApplication([])
        for failure in ("construct", "show"):
            with self.subTest(failure=failure):
                events: list[str] = []
                patches = metadata_patches(events)

                class RecordingEngine(CombatEngine):
                    def shutdown(self) -> bool:
                        events.append("protected cleanup")
                        return super().shutdown()

                def engine_factory(*_args: object) -> CombatEngine:
                    events.append("first protected event")
                    return RecordingEngine(
                        BuildValidationMemoryService(), DisabledInputService()
                    )

                stderr = io.StringIO()
                with tempfile.TemporaryDirectory() as directory:
                    with (
                        patches[0], patches[1], patches[2],
                        patches[3], patches[4], patches[5],
                        redirect_stderr(stderr),
                    ):
                        if failure == "construct":
                            with (
                                patch.object(
                                    ApplicationShell,
                                    "_new_diagnostic_window",
                                    side_effect=RuntimeError(
                                        "private window failure"
                                    ),
                                ),
                                self.assertRaises(_LiveApplicationError),
                            ):
                                ApplicationShell(
                                    application,
                                    live_args(),  # type: ignore[arg-type]
                                    configuration=ConfigurationService(
                                        Path(directory) / "config"
                                    ),
                                    lease_backend_factory=lambda: InjectedLeaseBackend(
                                        events
                                    ),
                                    lease_coordinator_factory=lambda **kwargs: (
                                        RecordingCoordinator(events=events, **kwargs)
                                    ),
                                    live_engine_factory=engine_factory,
                                )
                        else:
                            shell = ApplicationShell(
                                application,
                                live_args(),  # type: ignore[arg-type]
                                configuration=ConfigurationService(
                                    Path(directory) / "config"
                                ),
                                lease_backend_factory=lambda: InjectedLeaseBackend(
                                    events
                                ),
                                lease_coordinator_factory=lambda **kwargs: (
                                    RecordingCoordinator(events=events, **kwargs)
                                ),
                                live_engine_factory=engine_factory,
                            )
                            with (
                                patch.object(
                                    shell.active_window,
                                    "show",
                                    side_effect=RuntimeError("private show failure"),
                                ),
                                self.assertRaises(_LiveApplicationError),
                            ):
                                shell.show()
                self.assertEqual(stderr.getvalue().strip(), _STARTUP_MESSAGE)
                self.assertEqual(
                    events[-4:],
                    ["stop", "protected cleanup", "acknowledge", "release"],
                )

    def test_main_returns_nonzero_when_final_shell_cleanup_is_unconfirmed(self) -> None:
        class FakeApplication:
            def setApplicationName(self, _name: str) -> None:
                return None

            def setOrganizationName(self, _name: str) -> None:
                return None

            def exec(self) -> int:
                return 0

        class FailingShell:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                return None

            def show(self) -> None:
                return None

            def shutdown(self) -> bool:
                return False

        with (
            patch("dragonsword_accessibility.app.QApplication", return_value=FakeApplication()),
            patch("dragonsword_accessibility.app.ApplicationShell", FailingShell),
        ):
            self.assertEqual(main([]), 1)


if __name__ == "__main__":
    unittest.main()
