"""Left-side file explorer: open files and open-file requests."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import QModelIndex, Qt, Signal
from PySide6.QtGui import QStandardItem, QStandardItemModel
from PySide6.QtWidgets import QLabel, QPushButton, QTreeView, QVBoxLayout, QWidget

from csv_explorer.ingestion.reader import DuckDBCatalog, TableRef


class FileExplorer(QWidget):
    """Panel listing currently opened files.

    Emits ``open_requested`` when the user asks to open a new file, and
    ``file_opened`` with a :class:`TableRef` when an already-open file is
    activated (double-clicked).
    """

    open_requested = Signal()
    file_opened = Signal(object)

    def __init__(self, catalog: DuckDBCatalog, parent=None) -> None:
        super().__init__(parent)
        self._catalog = catalog

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 8, 12)
        layout.setSpacing(8)
        open_button = QPushButton("Open CSV…")
        open_button.clicked.connect(self.open_requested.emit)
        layout.addWidget(open_button)

        self._view = QTreeView()
        self._view.setRootIsDecorated(False)
        self._view.setAlternatingRowColors(True)
        self._view.setSelectionBehavior(QTreeView.SelectionBehavior.SelectRows)
        self._model = QStandardItemModel()
        self._model.setHorizontalHeaderLabels(["Open files"])
        self._view.setModel(self._model)
        self._view.doubleClicked.connect(self._on_activated)
        layout.addWidget(self._view)

        self.status_label = QLabel("No files open")
        layout.addWidget(self.status_label)

    def add_file(self, ref: TableRef) -> None:
        """Register an opened file in the explorer list."""
        item = QStandardItem(Path(ref.source_path).name)
        item.setToolTip(ref.source_path)
        item.setData(ref, role=Qt.ItemDataRole.UserRole)
        item.setEditable(False)
        self._model.appendRow(item)
        self._view.scrollTo(self._model.indexFromItem(item))
        count = self._model.rowCount()
        self.status_label.setText(f"{count:,} {'file' if count == 1 else 'files'} open")

    def clear(self) -> None:
        self._model.removeRows(0, self._model.rowCount())
        self.status_label.setText("No files open")

    def _on_activated(self, index: QModelIndex) -> None:
        item = self._model.itemFromIndex(index)
        if item is None:
            return
        ref: Optional[TableRef] = item.data(role=Qt.ItemDataRole.UserRole)
        if ref is not None:
            self.file_opened.emit(ref)
