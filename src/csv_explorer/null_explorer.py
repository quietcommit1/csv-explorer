"""NULL Record Explorer — find and inspect records with missing values.

Treats NULL, empty string, whitespace-only and literal ``"NULL"`` text as
distinct values unless the user explicitly configures otherwise
(project section 10).
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from csv_explorer.ingestion.reader import DuckDBCatalog, TableRef, fetch_preview, quote_identifier
from csv_explorer.ui.field_edit import key_columns

NULL_BG = QColor("#713c48")
PREVIEW_LIMIT = 1000


def build_null_condition(
    columns: list[str],
    *,
    include_null: bool,
    include_empty: bool,
    include_whitespace: bool,
    mode: str,  # "ANY" or "ALL"
) -> Optional[str]:
    """Build a WHERE-clause fragment matching rows with missing values.

    NULL, empty string and whitespace-only are distinct; literal ``"NULL"``
    text is never matched unless explicitly added.
    """
    per_column: list[str] = []
    for col in columns:
        parts: list[str] = []
        qcol = quote_identifier(col)
        if include_null:
            parts.append(f"{qcol} IS NULL")
        if include_empty:
            parts.append(f"{qcol} = ''")
        if include_whitespace:
            parts.append(f"regexp_full_match({qcol}, '[[:space:]]+')")
        if parts:
            per_column.append(f"({' OR '.join(parts)})")
    if not per_column:
        return None
    joiner = " OR " if mode == "ANY" else " AND "
    return f"({joiner.join(per_column)})"


class NullResultModel(QAbstractTableModel):
    """Read-only table model that highlights NULL cells."""

    def __init__(
        self,
        columns: list[str],
        rows: list[tuple],
        highlight_null: bool = True,
    ) -> None:
        super().__init__()
        self._columns = list(columns)
        self._rows = [tuple("" if v is None else str(v) for v in row) for row in rows]
        self._null_mask = [[v is None for v in row] for row in rows]
        self._highlight_null = highlight_null

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: ARG002
        return len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: ARG002
        return len(self._columns)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        r, c = index.row(), index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            if self._null_mask[r][c]:
                return "NULL"
            return self._rows[r][c]
        if (
            role == Qt.ItemDataRole.BackgroundRole
            and self._highlight_null
            and self._null_mask[r][c]
        ):
            return NULL_BG
        return None

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return self._columns[section]
        return str(section + 1)


class NullExplorerDialog(QDialog):
    """Dedicated dialog for finding records containing missing values."""

    def __init__(self, catalog: DuckDBCatalog, ref: TableRef, parent=None, *, jobs=None) -> None:
        super().__init__(parent)
        self._catalog = catalog
        self._ref = ref
        self._jobs = jobs
        self._busy = False
        self.setWindowTitle("NULL & duplicate records")
        self.resize(950, 650)

        layout = QVBoxLayout(self)
        scope = QHBoxLayout()
        self._check = QComboBox()
        self._check.addItems(["Missing values", "Duplicate keys"])
        self._key_column = QComboBox()
        for _, column in key_columns(ref):
            self._key_column.addItem(column.name)
        self._exact = QCheckBox("Exact key value")
        self._key = QLineEdit()
        self._key.setPlaceholderText("ID or roll number")
        self._key.setEnabled(False)
        self._exact.toggled.connect(self._key.setEnabled)
        for widget in (
            QLabel("Check"), self._check, QLabel("Key column"), self._key_column,
            self._exact, self._key,
        ):
            scope.addWidget(widget)
        layout.addLayout(scope)

        # ---- columns -------------------------------------------------
        col_group = QGroupBox("Columns to check")
        col_layout = QVBoxLayout(col_group)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMaximumHeight(210)
        col_widget = QWidget()
        col_inner = QVBoxLayout(col_widget)
        btn_row = QHBoxLayout()
        sel_all = QPushButton("Select all")
        sel_none = QPushButton("Select none")
        btn_row.addWidget(sel_all)
        btn_row.addWidget(sel_none)
        btn_row.addStretch()
        col_inner.addLayout(btn_row)
        self._col_checks: dict[str, QCheckBox] = {}
        for ci in ref.columns:
            cb = QCheckBox(ci.name)
            cb.setChecked(True)
            self._col_checks[ci.name] = cb
            col_inner.addWidget(cb)
        col_inner.addStretch()
        scroll.setWidget(col_widget)
        col_layout.addWidget(scroll)
        sel_all.clicked.connect(lambda: self._set_all(True))
        sel_none.clicked.connect(lambda: self._set_all(False))
        layout.addWidget(col_group)

        # ---- options -------------------------------------------------
        opt_group = QGroupBox("Match options")
        opt_layout = QVBoxLayout(opt_group)
        self._chk_null = QCheckBox("Include NULL values")
        self._chk_null.setChecked(True)
        self._chk_empty = QCheckBox("Include empty strings")
        self._chk_ws = QCheckBox("Include whitespace-only values")
        opt_layout.addWidget(self._chk_null)
        opt_layout.addWidget(self._chk_empty)
        opt_layout.addWidget(self._chk_ws)

        mode_layout = QHBoxLayout()
        mode_layout.addWidget(QLabel("Match"))
        self._mode_any = QCheckBox("ANY column matches")
        self._mode_any.setChecked(True)
        self._mode_all = QCheckBox("ALL columns match")
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        self._mode_group.addButton(self._mode_any)
        self._mode_group.addButton(self._mode_all)
        mode_layout.addWidget(self._mode_any)
        mode_layout.addWidget(self._mode_all)
        mode_layout.addStretch()
        opt_layout.addLayout(mode_layout)
        layout.addWidget(opt_group)

        # ---- execute -------------------------------------------------
        self._exec_btn = QPushButton("Run check")
        self._exec_btn.setObjectName("primaryButton")
        self._exec_btn.clicked.connect(self._run)
        layout.addWidget(self._exec_btn)
        self._check.currentIndexChanged.connect(lambda index: col_group.setVisible(index == 0))
        self._check.currentIndexChanged.connect(lambda index: opt_group.setVisible(index == 0))

        # ---- results -------------------------------------------------
        self._count_label = QLabel("No results")
        self._count_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._count_label)
        self._table = QTableView()
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        layout.addWidget(self._table, stretch=1)

        # ---- export --------------------------------------------------
        exp_layout = QHBoxLayout()
        self._export_btn = QPushButton("Export all matches…")
        self._export_btn.setEnabled(False)
        self._export_btn.clicked.connect(self._export)
        exp_layout.addWidget(self._export_btn)
        exp_layout.addStretch()
        layout.addLayout(exp_layout)

        self._last_columns: list[str] = []
        self._last_rows: list[tuple] = []
        self._last_query: tuple[str, list[str]] | None = None

    # -- internal ------------------------------------------------------
    def _set_all(self, checked: bool) -> None:
        for cb in self._col_checks.values():
            cb.setChecked(checked)

    def _selected_columns(self) -> list[str]:
        return [name for name, cb in self._col_checks.items() if cb.isChecked()]

    def _mode(self) -> str:
        return "ANY" if self._mode_any.isChecked() else "ALL"

    def _run(self) -> None:
        self._export_btn.setEnabled(False)
        self._last_rows = []
        self._last_query = None
        old_model = self._table.model()
        self._table.setModel(None)
        if old_model is not None:
            old_model.deleteLater()
        table = quote_identifier(self._ref.name)
        key = quote_identifier(self._key_column.currentText())
        exact = self._exact.isChecked()
        key_filter = f" AND {key} = ?" if exact else ""
        params = [self._key.text()] if exact else []
        duplicates = self._check.currentIndex() == 1
        if duplicates:
            sql = (
                f"WITH duplicates AS (SELECT {key} FROM {table} "
                f"WHERE {key} IS NOT NULL{key_filter} GROUP BY {key} HAVING COUNT(*) > 1) "
                f"SELECT * FROM {table} SEMI JOIN duplicates USING ({key})"
            )
        else:
            columns = self._selected_columns()
            condition = build_null_condition(
                columns,
                include_null=self._chk_null.isChecked(),
                include_empty=self._chk_empty.isChecked(),
                include_whitespace=self._chk_ws.isChecked(),
                mode=self._mode(),
            )
            if condition is None:
                self._count_label.setText("Select at least one column and one match option.")
                return
            if exact and self._key_column.currentText() not in columns:
                columns.insert(0, self._key_column.currentText())
            qcols = ", ".join(map(quote_identifier, columns))
            sql = f"SELECT {qcols} FROM {table} WHERE {condition}{key_filter}"

        def query(_progress):
            cur = self._catalog.connection().execute(f"{sql} LIMIT {PREVIEW_LIMIT + 1}", params)
            cols = [str(d[0]) for d in cur.description]
            return cols, fetch_preview(cur, PREVIEW_LIMIT)

        def done(result, error):
            self._busy = False
            self._exec_btn.setEnabled(True)
            if error:
                self._count_label.setText(f"Check failed. {error}")
                return
            self._last_columns, (rows, more) = result
            self._last_rows = rows
            self._last_query = sql, params
            self._count_label.setText(
                f"Showing the first {len(rows):,} matches"
                if more else f"{len(rows):,} matching record(s)"
            )
            self._export_btn.setEnabled(bool(rows))
            model = NullResultModel(self._last_columns, self._last_rows)
            model.setParent(self._table)
            self._table.setModel(model)

        self._count_label.setText("Checking records…")
        self._busy = True
        self._exec_btn.setEnabled(False)
        if self._jobs:
            self._jobs.submit("Checking records", query, done)
        else:
            try:
                result = query(None)
            except Exception as error:
                done(None, error)
            else:
                done(result, None)

    def reject(self):
        if not self._busy:
            super().reject()

    def closeEvent(self, event):
        if self._busy:
            event.ignore()
        else:
            super().closeEvent(event)

    def _export(self) -> None:
        if not self._last_query:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export all matching records",
            "record_check.csv",
            "CSV (*.csv)",
        )
        if not path:
            return
        sql, params = self._last_query

        def export(_progress):
            return self._catalog.export_csv(sql, params, path)

        def done(count, error):
            self._busy = False
            self._exec_btn.setEnabled(True)
            self._export_btn.setEnabled(True)
            if error:
                QMessageBox.critical(self, "Export failed", str(error))
                self._count_label.setText("Export failed")
            else:
                self._count_label.setText(f"Exported {count:,} matching records")

        self._count_label.setText("Exporting matching records…")
        self._busy = True
        self._export_btn.setEnabled(False)
        self._exec_btn.setEnabled(False)
        if self._jobs:
            self._jobs.submit("Exporting matching records", export, done)
        else:
            try:
                count = export(None)
            except Exception as error:
                done(None, error)
            else:
                done(count, None)
