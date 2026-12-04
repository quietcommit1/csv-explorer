"""SQL editor tab with query execution and a read-only results grid."""

from __future__ import annotations

from pathlib import Path

import duckdb
from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from csv_explorer.ingestion.edit import supports_edit
from csv_explorer.ingestion.reader import DuckDBCatalog, fetch_preview
from csv_explorer.ingestion.sql_update import parse_update, target
from csv_explorer.ui.sql_code import SqlCodeEditor

PREVIEW_LIMIT = 1000


class SqlResultModel(QAbstractTableModel):
    def __init__(self, columns: list[str], rows: list[tuple], offset=0, parent=None) -> None:
        super().__init__(parent)
        self._columns = list(columns)
        self._rows = list(rows)
        self._offset = offset

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: ARG002
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: ARG002
        return len(self._columns)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        value = self._rows[index.row()][index.column()]
        if role == Qt.ItemDataRole.DisplayRole:
            return "NULL" if value is None else str(value)
        if role == Qt.ItemDataRole.ToolTipRole:
            return "SQL NULL" if value is None else str(value)
        if role == Qt.ItemDataRole.UserRole:
            return value
        if role == Qt.ItemDataRole.ForegroundRole and value is None:
            return QColor("#a7b9dd")
        return None

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return self._columns[section]
        return f"{self._offset + section + 1:,}"


class SqlEditorTab(QWidget):
    source_updated = Signal(object)

    def __init__(self, catalog: DuckDBCatalog, jobs, refs=(), source=None, parent=None) -> None:
        super().__init__(parent)
        self._catalog = catalog
        self._jobs = jobs
        self.source = source

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(9)

        self._editor = SqlCodeEditor()
        self.setFocusProxy(self._editor)
        for ref in refs:
            self.add_source(ref)
        btn_row = QHBoxLayout()
        self._run_btn = QPushButton("Run query")
        self._run_btn.setObjectName("primaryButton")
        self._run_btn.setToolTip("Run the selected SQL or the whole editor (Ctrl+Enter)")
        self._run_btn.clicked.connect(self._run_query)
        shortcut = QShortcut(QKeySequence("Ctrl+Return"), self)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(self._run_query)
        btn_row.addWidget(self._run_btn)
        self._source_label = QLabel()
        self._source_label.setTextFormat(Qt.TextFormat.PlainText)
        btn_row.addWidget(self._source_label, 1)
        btn_row.addStretch()
        self._position = QLabel()
        self._editor.cursorPositionChanged.connect(self._show_position)
        self._show_position()
        btn_row.addWidget(self._position)
        layout.addLayout(btn_row)

        panels = QSplitter(Qt.Orientation.Vertical)
        panels.addWidget(self._editor)
        self._results = QTableView()
        self._results.setAlternatingRowColors(True)
        header = self._results.horizontalHeader()
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        panels.addWidget(self._results)
        panels.setChildrenCollapsible(False)
        panels.setSizes([280, 340])
        layout.addWidget(panels, stretch=1)

        self._status = QLabel("Ready")
        layout.addWidget(self._status)
        if source is not None:
            self.prepare_source(source)

    def add_source(self, ref):
        self._editor.add_source(ref)

    def prepare_source(self, ref):
        self.source = ref
        self._editor.default_table = ref.name
        self._source_label.setText(f"{ref.name}  ·  {Path(ref.source_path).name}")
        self._source_label.setToolTip(ref.source_path)
        self._editor.setPlainText(f"SELECT *\nFROM {ref.name}\nLIMIT 100;")

    def is_blank(self):
        return self.source is None and not self._editor.toPlainText().strip()

    def _show_position(self):
        cursor = self._editor.textCursor()
        self._position.setText(f"Ln {cursor.blockNumber() + 1}, Col {cursor.positionInBlock() + 1}")

    def _run_query(self) -> None:
        cursor = self._editor.textCursor()
        sql = (cursor.selection().toPlainText() if cursor.hasSelection()
               else self._editor.toPlainText()).strip()
        if not sql or not self._run_btn.isEnabled():
            return
        table = target(sql)
        if table:
            ref = self._catalog.find_source(table[0])
            if ref is not None:
                self._save_update(ref, sql, table[1])
                return
        self._run_btn.setEnabled(False)
        self._status.setText("Running query…")

        def query(_progress):
            con = self._catalog.connection()
            statements = con.extract_statements(sql)
            bounded_sql = sql
            if len(statements) == 1 and statements[0].type == duckdb.StatementType.SELECT:
                bounded_sql = con.sql(sql).limit(PREVIEW_LIMIT + 1).sql_query()
            cursor = con.execute(bounded_sql)
            columns = [desc[0] for desc in cursor.description or ()]
            return columns, fetch_preview(cursor, PREVIEW_LIMIT)

        def done(result, error):
            self._run_btn.setEnabled(True)
            if error:
                self._status.setText("Query failed")
                QMessageBox.critical(self, "SQL error", str(error))
                return
            columns, (rows, more) = result
            old_model = self._results.model()
            self._results.setModel(
                SqlResultModel(columns, rows, parent=self._results)
            )
            if old_model is not None:
                old_model.deleteLater()
            prefix = "First " if more else ""
            self._status.setText(
                f"{prefix}{len(rows):,} rows displayed  ·  {len(columns):,} columns"
            )

        self._jobs.submit("Running SQL query", query, done)

    def _save_update(self, ref, sql, position):
        try:
            key_column, key, changes = parse_update(sql, position, ref.columns)
            if not supports_edit(ref):
                raise ValueError("Saving requires a supported encoding and separator.")
        except ValueError as error:
            self._status.setText("CSV update could not run")
            QMessageBox.warning(self, "CSV update", str(error))
            return
        confirmation = QMessageBox(self)
        confirmation.setIcon(QMessageBox.Icon.Warning)
        confirmation.setWindowTitle("Save CSV update")
        confirmation.setTextFormat(Qt.TextFormat.PlainText)
        filename = Path(ref.source_path).name
        key_name = ref.columns[key_column].name
        confirmation.setText(
            f"Update {len(changes):,} field(s) in {filename} where {key_name} = {key!r}?"
        )
        confirmation.setInformativeText(
            "This replaces the original file after the key matches exactly one record."
        )
        confirmation.setStandardButtons(
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel
        )
        confirmation.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if confirmation.exec() != QMessageBox.StandardButton.Save:
            return
        self._run_btn.setEnabled(False)
        self._status.setText("Saving CSV update…")

        def save(progress):
            return self._catalog.update_fields(ref, key_column, key, changes, progress)

        def done(changed, error):
            self._run_btn.setEnabled(True)
            if error:
                self._status.setText("CSV update failed")
                QMessageBox.critical(self, "CSV update failed", str(error))
            elif changed:
                self._status.setText(f"Saved one record in {ref.name}")
                self.source_updated.emit(ref)
            else:
                self._status.setText("The record already contains those values")

        self._jobs.submit("Preparing CSV update", save, done)
