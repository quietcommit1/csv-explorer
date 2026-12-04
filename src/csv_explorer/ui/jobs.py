"""Run catalog operations in order while keeping the Qt event loop free."""

from PySide6.QtCore import QObject, QThread, Signal, Slot


class _Worker(QObject):
    progress = Signal(str, int)
    finished = Signal(object, object)

    @Slot(object)
    def run(self, operation):
        try:
            result = operation(self.progress.emit)
        except Exception as exc:
            self.finished.emit(None, exc)
        else:
            self.finished.emit(result, None)


class Jobs(QObject):
    progress = Signal(str, int)
    idle = Signal()
    _run = Signal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self._pending = []
        self._done = None
        self._thread = QThread(self)
        self._worker = _Worker()
        self._worker.moveToThread(self._thread)
        self._run.connect(self._worker.run)
        self._worker.progress.connect(self.progress)
        self._worker.finished.connect(self._finished)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.start()

    @property
    def busy(self):
        return self._done is not None

    def submit(self, label, operation, done):
        self._pending.append((label, operation, done))
        if not self.busy:
            self._start_next()

    def _start_next(self):
        if self._pending:
            label, operation, self._done = self._pending.pop(0)
            self.progress.emit(label, -1)
            self._run.emit(operation)
        else:
            self.idle.emit()

    @Slot(object, object)
    def _finished(self, result, error):
        try:
            self._done(result, error)
        finally:
            self._done = None
            self._start_next()

    def close(self):
        self._thread.quit()
        self._thread.wait()
