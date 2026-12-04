"""GUI smoke tests for CSV Explorer (Phase 4).

Runs with the Qt offscreen platform so no display is required.
"""

from __future__ import annotations

import csv
import os
from time import monotonic

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QPushButton  # noqa: E402

from csv_explorer.ingestion.reader import DuckDBCatalog  # noqa: E402
from csv_explorer.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app


def test_main_window_creates(qapp):
    window = MainWindow()
    assert "CSV Explorer" in window.windowTitle()
    assert window.tabs.count() >= 1  # one seed SQL tab
    window.close()


def test_open_csv_displays(qapp, tmp_path):
    path = tmp_path / "sample.csv"
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["name", "code"])
        writer.writerow(["Alice", "0000123"])
        writer.writerow(["Bob", "001.00"])

    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path), options=None)
        assert len(ref.columns) == 2
        rows = catalog.connection().execute(f'SELECT * FROM "{ref.name}"').fetchall()
        assert rows == [("Alice", "0000123"), ("Bob", "001.00")]
        assert catalog.row_count(ref.name) == 2
    finally:
        catalog.close()


def test_background_open_populates_preview_and_sql_columns(qapp, tmp_path, monkeypatch):
    path = tmp_path / "rolls.csv"
    path.write_bytes(b'Roll Number,"Group ""Name"""\r\n' + b"001,A\r\n" * 1001)
    window = MainWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _, title, message: errors.append(message))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(path), "CSV"))

    def wait_until_idle():
        deadline = monotonic() + 10
        while window._jobs.busy and monotonic() < deadline:
            QTest.qWait(10)
        assert not window._jobs.busy
        assert not errors

    try:
        window.file_explorer.findChild(QPushButton).click()
        assert window._jobs.busy and not window._progress.isHidden()
        wait_until_idle()
        sql = window.tabs.currentWidget()
        assert sql._editor.toPlainText() == "SELECT *\nFROM t1\nLIMIT 100;"
        assert sql._results.model() is None
        sql._run_btn.click()
        wait_until_idle()
        assert sql._results.model().rowCount() == 100
        data = window.tabs.widget(1)
        assert data._grid.model().rowCount() == 1000
        assert data._filter_column.parentWidget().isHidden()
        assert data._ref.row_count is None
        data._next.click()
        wait_until_idle()
        assert data._grid.model().rowCount() == 1
        assert not data._next.isEnabled()
        editor = sql._editor
        editor.setPlainText("SELECT \nFROM t1")
        editor.moveCursor(editor.textCursor().MoveOperation.EndOfLine)
        QTest.keyClicks(editor, "Gro")
        assert editor._completion.currentCompletion() == 'Group "Name"'
        QTest.keyClick(editor, Qt.Key.Key_Tab)
        assert editor.toPlainText() == 'SELECT "Group ""Name"""\nFROM t1'
        sql._run_query()
        wait_until_idle()
        assert sql._results.model().rowCount() == 1000
        assert sql._status.text().startswith("First 1,000 rows")
        script = editor.toPlainText()
        second_file = tmp_path / "other.csv"
        second_file.write_bytes(b"id,status\n002,Ready\n")
        window._load_file(str(second_file))
        wait_until_idle()
        second_sql = window.tabs.currentWidget()
        assert second_sql._editor.toPlainText() == "SELECT *\nFROM t2\nLIMIT 100;"
        assert editor.toPlainText() == script
        second_sql._editor.setPlainText("SELECT * FROM ")
        second_sql._editor.moveCursor(editor.textCursor().MoveOperation.End)
        QTest.keyClicks(second_sql._editor, "t")
        assert second_sql._editor._completion.completionCount() == 2
    finally:
        window.close()


def test_combined_grid_filters_and_sql_update(qapp, tmp_path, monkeypatch):
    path = tmp_path / "rolls.csv"
    head = b'Roll,State,"Review ""note""",Empty\r\n'
    untouched = b'1,Other,"keep",\r\n' * 1100
    path.write_bytes(head + untouched + b'001,Ready,"old",""\r\n002,Ready,"keep",""')
    window = MainWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _, title, message: errors.append(message))
    monkeypatch.setattr(QMessageBox, "warning", lambda _, title, message: errors.append(message))
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Save)

    def wait_until_idle():
        deadline = monotonic() + 10
        while window._jobs.busy and monotonic() < deadline:
            QTest.qWait(10)
        assert not window._jobs.busy
        assert not errors

    try:
        window._load_file(str(path))
        wait_until_idle()
        data = window.tabs.widget(1)
        assert data._ref.name == "t1"
        data._filter_column.setCurrentText("State")
        data._filter_operator.setCurrentText("Equals")
        data._filter_value.setText("Ready")
        data._filter_apply.click()
        wait_until_idle()
        assert data._grid.model().rowCount() == 2
        data._filter_column.setCurrentText("Roll")
        data._filter_operator.setCurrentText("Starts with")
        data._filter_value.setText("001")
        data._filter_apply.click()
        wait_until_idle()
        assert data._grid.model().rowCount() == 1
        data._count.click()
        wait_until_idle()
        assert data._count.text() == "1 match"

        sql = window.tabs.widget(0)
        sql._editor.setPlainText(
            "-- update one roll\nUPDATE t1\n"
            "SET State = 'Done', \"Review \"\"note\"\"\" = 'Sam''s, yes', Empty = NULL\n"
            "WHERE Roll = '001';"
        )
        assert sql._editor.blockCount() == 4
        sql._run_btn.click()
        wait_until_idle()
        assert sql._status.text() == "Saved one record in t1"
        assert path.read_bytes() == (
            head + untouched + b'001,Done,"Sam\'s, yes",\r\n002,Ready,"keep",""'
        )
        assert data._grid.model().rowCount() == 0
        data._filter_clear.click()
        wait_until_idle()
        assert data._grid.model().rowCount() == 1000

        sql._editor.setPlainText("SELECT State, Empty FROM csv_tbl_1 WHERE Roll = '001';")
        sql._run_btn.click()
        wait_until_idle()
        assert sql._results.model()._rows == [("Done", None)]
    finally:
        window.close()
