"""Form for a format-preserving update by exact key."""

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)


def key_columns(ref):
    def preferred(item):
        name = re.sub(r"[^a-z0-9]", "", item[1].name.lower())
        return name not in {"id", "roll", "rollno", "rollnumber"} and not name.endswith("id")

    return sorted(enumerate(ref.columns), key=preferred)


class FieldEditDialog(QDialog):
    def __init__(self, catalog, ref, jobs, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Update one field")
        self.setMinimumWidth(480)
        self._catalog = catalog
        self._ref = ref
        self._jobs = jobs
        self._busy = False
        self.changed = False

        layout = QVBoxLayout(self)
        note = QLabel(
            "Save to the original file using a key that matches exactly one record. "
            "CSV Explorer writes a temporary copy beside the source before replacing it."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        form = QFormLayout()
        self._key_column = QComboBox()
        for index, column in key_columns(ref):
            self._key_column.addItem(column.name, index)
        self._key = QLineEdit()
        self._key.setPlaceholderText("Enter the exact ID or roll number")
        self._column = QComboBox()
        for index, column in enumerate(ref.columns):
            self._column.addItem(column.name, index)
        self._value = QPlainTextEdit()
        self._value.setPlaceholderText("Leave blank to save an empty string")
        self._value.setMaximumHeight(100)
        form.addRow("Key column", self._key_column)
        form.addRow("Key value", self._key)
        form.addRow("Field to update", self._column)
        form.addRow("New value", self._value)
        layout.addLayout(form)
        self._status = QLabel()
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._progress = QProgressBar()
        self._progress.hide()
        layout.addWidget(self._progress)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)
        self._cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        self._save = QPushButton("Save to original")
        self._save.setObjectName("primaryButton")
        self._save.clicked.connect(self._save_field)
        buttons.addButton(self._save, QDialogButtonBox.ButtonRole.AcceptRole)
        layout.addWidget(buttons)

    def select_cell(self, index):
        self._column.setCurrentIndex(index.column())
        key_column = self._key_column.currentData()
        key_index = index.siblingAtColumn(key_column)
        key = key_index.data(Qt.ItemDataRole.UserRole)
        if isinstance(key, str) and key and "\r" not in key and "\n" not in key:
            self._key.setText(key)

    def _save_field(self):
        key = self._key.text()
        if not key:
            self._status.setText("Enter an exact key value.")
            return
        key_column = self._key_column.currentData()
        column = self._column.currentData()
        value = self._value.toPlainText()
        self._busy = True
        fields = (self._key_column, self._key, self._column, self._value, self._save, self._cancel)
        for field in fields:
            field.setEnabled(False)
        self._progress.show()
        self._show_progress("Waiting to save", -1)

        def save(progress):
            return self._catalog.update_field(self._ref, key_column, key, column, value, progress)

        def done(changed, error):
            self._jobs.progress.disconnect(self._show_progress)
            self._busy = False
            self._progress.hide()
            for field in fields:
                field.setEnabled(True)
            if error:
                self._status.setText(str(error))
            elif changed:
                self.changed = True
                self.accept()
            else:
                self._status.setText("The field already contains that value.")

        self._jobs.progress.connect(self._show_progress)
        self._jobs.submit("Preparing source update", save, done)

    def _show_progress(self, label, percent):
        self._status.setText(label)
        self._progress.setRange(0, 0 if percent < 0 else 100)
        self._progress.setValue(percent)

    def reject(self):
        if not self._busy:
            super().reject()

    def closeEvent(self, event):
        if self._busy:
            event.ignore()
        else:
            super().closeEvent(event)
