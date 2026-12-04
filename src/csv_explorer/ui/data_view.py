"""Bounded CSV previews and source-file actions."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from csv_explorer.ingestion.edit import supports_edit
from csv_explorer.ingestion.reader import fetch_preview, quote_identifier
from csv_explorer.null_explorer import NullExplorerDialog
from csv_explorer.ui.field_edit import FieldEditDialog
from csv_explorer.ui.sql_editor import SqlResultModel

ENABLE_COLUMN_FILTERS = False


class DataView(QWidget):
    FILTERS = {
        "Contains": "contains({column}, ?)",
        "Equals": "{column} = ?",
        "Starts with": "starts_with({column}, ?)",
        "Ends with": "ends_with({column}, ?)",
        "Is NULL": "{column} IS NULL",
        "Is not NULL": "{column} IS NOT NULL",
        "Is empty": "{column} = ''",
    }

    def __init__(self, catalog, ref, jobs, parent=None):
        super().__init__(parent)
        self._catalog = catalog
        self._ref = ref
        self._jobs = jobs
        self._page = 0
        self._offsets = [0]
        self._more = False
        self._columns = [column.name for column in ref.columns]
        self._table_name = quote_identifier(ref.name)
        self._filters: dict[str, tuple[str, str]] = {}
        self._loading = False
        self._generation = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(9)
        title = QLabel()
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setText(Path(ref.source_path).name)
        title.setObjectName("datasetTitle")
        title.setToolTip(ref.source_path)
        layout.addWidget(title)

        actions = QHBoxLayout()
        format_info = f"{len(ref.columns):,} columns   ·   {ref.encoding.upper()}"
        actions.addWidget(
            QLabel(f"SQL table  {ref.name}   ·   {format_info}")
        )
        actions.addStretch()
        self._count = QPushButton("Count rows")
        self._count.clicked.connect(self._count_rows)
        actions.addWidget(self._count)
        self._quality = QPushButton("NULL and duplicates")
        self._quality.clicked.connect(self._show_quality)
        actions.addWidget(self._quality)
        self._edit = QPushButton("Update field…")
        self._edit.clicked.connect(self._edit_field)
        if not supports_edit(ref):
            self._edit.setToolTip("Saving requires a supported single-character separator.")
        actions.addWidget(self._edit)
        layout.addLayout(actions)

        filter_bar = QWidget()
        filters = QHBoxLayout(filter_bar)
        filters.setContentsMargins(0, 0, 0, 0)
        filters.addWidget(QLabel("Column filter"))
        self._filter_column = QComboBox()
        self._filter_column.addItems(self._columns)
        self._filter_column.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._filter_column.setMinimumContentsLength(16)
        self._filter_column.currentTextChanged.connect(self._show_column_filter)
        filters.addWidget(self._filter_column)
        self._filter_operator = QComboBox()
        self._filter_operator.addItems(self.FILTERS)
        self._filter_operator.currentTextChanged.connect(self._filter_operator_changed)
        filters.addWidget(self._filter_operator)
        self._filter_value = QLineEdit()
        self._filter_value.setPlaceholderText("Exact text, including leading zeros")
        self._filter_value.returnPressed.connect(self._apply_filter)
        filters.addWidget(self._filter_value, 1)
        self._filter_apply = QPushButton("Apply filter")
        self._filter_apply.clicked.connect(self._apply_filter)
        filters.addWidget(self._filter_apply)
        self._filter_remove = QPushButton("Remove")
        self._filter_remove.clicked.connect(self._remove_filter)
        filters.addWidget(self._filter_remove)
        self._filter_clear = QPushButton("Clear all")
        self._filter_clear.clicked.connect(self._clear_filters)
        filters.addWidget(self._filter_clear)
        layout.addWidget(filter_bar)
        filter_bar.setVisible(ENABLE_COLUMN_FILTERS)
        self._filter_status = QLabel()
        self._filter_status.setTextFormat(Qt.TextFormat.PlainText)
        self._filter_status.hide()
        layout.addWidget(self._filter_status)

        self._grid = QTableView()
        self._grid.setAlternatingRowColors(True)
        self._grid.verticalHeader().setDefaultSectionSize(26)
        header = self._grid.horizontalHeader()
        header.setDefaultSectionSize(150)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        if ENABLE_COLUMN_FILTERS:
            header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            header.customContextMenuRequested.connect(self._select_filter_column)
            header.setToolTip("Right-click a column header to choose its filter.")
        layout.addWidget(self._grid, 1)

        nav = QHBoxLayout()
        nav.addWidget(QLabel("Rows per page"))
        self._size = QComboBox()
        self._size.addItems(["100", "1000", "10000"])
        self._size.setCurrentText("1000")
        self._size.currentTextChanged.connect(self._change_size)
        nav.addWidget(self._size)
        nav.addStretch()
        self._info = QLabel()
        nav.addWidget(self._info)
        self._previous = QPushButton("Previous")
        self._previous.clicked.connect(lambda: self._load_page(self._page - 1))
        nav.addWidget(self._previous)
        self._next = QPushButton("Next")
        self._next.clicked.connect(lambda: self._load_page(self._page + 1))
        nav.addWidget(self._next)
        layout.addLayout(nav)
        self._load_page(0)

    def _set_busy(self, busy):
        self._loading = busy
        self._size.setEnabled(not busy)
        self._count.setEnabled(not busy)
        self._quality.setEnabled(not busy)
        self._edit.setEnabled(not busy and supports_edit(self._ref))
        self._previous.setEnabled(not busy and self._page > 0)
        self._next.setEnabled(not busy and self._more)
        self._filter_column.setEnabled(not busy)
        self._filter_operator.setEnabled(not busy)
        self._filter_apply.setEnabled(not busy)
        self._filter_remove.setEnabled(
            not busy and self._filter_column.currentText() in self._filters
        )
        self._filter_clear.setEnabled(not busy and bool(self._filters))
        self._filter_operator_changed()

    def _load_page(self, page):
        size = int(self._size.currentText())
        offset = self._offsets[page]
        generation = self._generation
        where, values = self._filter_query()
        self._set_busy(True)
        self._info.setText(f"Loading page {page + 1:,}…")

        def read(_progress):
            cursor = self._catalog.connection().execute(
                f"SELECT * FROM {self._table_name}{where} LIMIT ? OFFSET ?",
                [*values, size + 1, offset],
            )
            return fetch_preview(cursor, size)

        def done(result, error):
            if generation != self._generation:
                return
            if error:
                old_model = self._grid.model()
                self._grid.setModel(None)
                if old_model is not None:
                    old_model.deleteLater()
                self._more = False
                self._info.setText(f"Could not load page {page + 1:,}")
                self._info.setToolTip(str(error))
            else:
                rows, self._more = result
                self._page = page
                self._offsets[page + 1:] = [offset + len(rows)] if self._more else []
                old_model = self._grid.model()
                columns = [
                    f"{name}  ▾" if name in self._filters else name for name in self._columns
                ]
                model = SqlResultModel(columns, rows, offset, self._grid)
                self._grid.setModel(model)
                if old_model is not None:
                    old_model.deleteLater()
                self._info.setToolTip("")
                self._describe_page()
            self._set_busy(False)

        self._jobs.submit(f"Loading page {page + 1:,}", read, done)

    def _change_size(self, _text):
        self.refresh()

    def refresh(self):
        self._generation += 1
        self._count.setText("Count matches" if self._filters else "Count rows")
        self._page = 0
        self._more = False
        self._offsets = [0]
        self._load_page(0)

    def _select_filter_column(self, point):
        index = self._grid.horizontalHeader().logicalIndexAt(point)
        if not self._loading and index >= 0:
            self._filter_column.setCurrentIndex(index)
            focus = self._filter_value if self._filter_value.isEnabled() else self._filter_operator
            focus.setFocus()

    def _filter_operator_changed(self):
        clause = self.FILTERS[self._filter_operator.currentText()]
        self._filter_value.setEnabled(not self._loading and "?" in clause)

    def _show_column_filter(self, column):
        operator, value = self._filters.get(column, ("Contains", ""))
        self._filter_operator.setCurrentText(operator)
        self._filter_value.setText(value)
        self._filter_remove.setEnabled(not self._loading and column in self._filters)

    def _apply_filter(self):
        column = self._filter_column.currentText()
        self._filters[column] = self._filter_operator.currentText(), self._filter_value.text()
        self._filters_changed()

    def _remove_filter(self):
        self._filters.pop(self._filter_column.currentText(), None)
        self._filters_changed()

    def _clear_filters(self):
        self._filters.clear()
        self._filters_changed()

    def _filters_changed(self):
        self._show_column_filter(self._filter_column.currentText())
        names = ", ".join(self._filters)
        self._filter_status.setText(f"Filtered columns  ·  {names}")
        self._filter_status.setVisible(bool(self._filters))
        self.refresh()

    def _filter_query(self):
        clauses, params = [], []
        for column, (operator, value) in self._filters.items():
            clause = self.FILTERS[operator].format(column=quote_identifier(column))
            if "?" in self.FILTERS[operator]:
                params.append(value)
            clauses.append(clause)
        return (" WHERE " + " AND ".join(clauses), params) if clauses else ("", [])

    def _describe_page(self):
        model = self._grid.model()
        rows = model.rowCount() if model is not None else 0
        self._info.setText(f"Page {self._page + 1:,}  ·  {rows:,} displayed")

    def _count_rows(self):
        self._set_busy(True)
        self._count.setText("Counting…")
        where, values = self._filter_query()
        generation = self._generation

        def count(_progress):
            if not where:
                return self._catalog.row_count(self._ref.name)
            return self._catalog.connection().execute(
                f"SELECT COUNT(*) FROM {self._table_name}{where}", values
            ).fetchone()[0]

        def done(total, error):
            if generation != self._generation:
                return
            singular, plural = ("match", "matches") if where else ("row", "rows")
            self._count.setText(
                f"Count {plural}" if error else f"{total:,} {singular if total == 1 else plural}"
            )
            self._count.setToolTip(str(error) if error else "")
            self._set_busy(False)

        self._jobs.submit("Counting records", count, done)

    def _show_quality(self):
        dialog = NullExplorerDialog(self._catalog, self._ref, self, jobs=self._jobs)
        dialog.exec()
        dialog.deleteLater()

    def _edit_field(self):
        dialog = FieldEditDialog(self._catalog, self._ref, self._jobs, self)
        index = self._grid.currentIndex()
        if index.isValid():
            dialog.select_cell(index)
        dialog.exec()
        if dialog.changed:
            self.refresh()
        dialog.deleteLater()
