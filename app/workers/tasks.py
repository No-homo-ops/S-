from __future__ import annotations

import threading
import traceback
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, Qt, QTimer, Signal, Slot


class WorkerSignals(QObject):
    finished = Signal()
    error = Signal(str)
    error_obj = Signal(object)
    result = Signal(object)


@dataclass
class Task(QRunnable):
    fn: Callable[..., Any]
    args: tuple = ()
    kwargs: dict | None = None

    def __post_init__(self) -> None:
        QRunnable.__init__(self)
        self.signals = WorkerSignals()
        self.kwargs = self.kwargs or {}
        # Keep the Python wrapper (and its signals) alive until callbacks finish.
        self.setAutoDelete(False)

    @Slot()
    def run(self) -> None:
        try:
            result = self.fn(*self.args, **self.kwargs)
        except Exception as e:
            traceback.print_exc()
            self.signals.error.emit(traceback.format_exc(limit=3))
            self.signals.error_obj.emit(e)
        else:
            self.signals.result.emit(result)
        finally:
            self.signals.finished.emit()


# QThreadPool does not hold a Python reference to QRunnable objects. If the caller
# drops the returned Task, PySide6 may garbage-collect its WorkerSignals before
# the worker finishes, silently losing result/error callbacks. Keep strong
# references until the finished signal has been processed on the GUI thread.
_ACTIVE_TASKS: dict[int, Task] = {}
_TASKS_LOCK = threading.Lock()


def _release_task(key: int) -> None:
    with _TASKS_LOCK:
        _ACTIVE_TASKS.pop(key, None)


def run_task(pool, fn: Callable[..., Any], *args, on_result=None, on_error=None, on_error_obj=None, on_finished=None, **kwargs):
    task = Task(fn=fn, args=args, kwargs=kwargs or None)
    key = id(task)
    with _TASKS_LOCK:
        _ACTIVE_TASKS[key] = task

    # Always marshal worker results/errors back to the receiver's Qt thread.
    queued = Qt.ConnectionType.QueuedConnection
    if on_result:
        task.signals.result.connect(on_result, queued)
    if on_error:
        task.signals.error.connect(on_error, queued)
    if on_error_obj:
        task.signals.error_obj.connect(on_error_obj, queued)
    if on_finished:
        task.signals.finished.connect(on_finished, queued)
    task.signals.finished.connect(lambda: QTimer.singleShot(0, lambda: _release_task(key)), queued)
    pool.start(task)
    return task
