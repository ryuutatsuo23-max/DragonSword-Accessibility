"""One owned single-shot Qt timer for armed diagnostic coordination."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QTimer, Qt


class QtSingleShotTimer:
    """Keep one QTimer single-shot for every schedule in one invocation."""

    def __init__(self, callback: Callable[[], None]) -> None:
        self._timer = QTimer()
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(callback)

    def start(self, milliseconds: int) -> None:
        self._timer.start(milliseconds)

    def stop(self) -> None:
        self._timer.stop()

    @property
    def is_active(self) -> bool:
        return self._timer.isActive()

    @property
    def is_single_shot(self) -> bool:
        return self._timer.isSingleShot()
