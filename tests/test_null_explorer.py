"""Tests for the NULL Record Explorer (mandatory feature, section 10)."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox  # noqa: E402

from csv_explorer.ingestion.reader import (  # noqa: E402
    ColumnInfo,
    DuckDBCatalog,
    TableRef,
)
from csv_explorer.null_explorer import (  # noqa: E402
    NullExplorerDialog,
    build_null_condition,
)


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    yield app
    # Close any remaining top-level windows so the offscreen Qt process exits.
    for widget in app.topLevelWidgets():
        widget.close()


def test_build_condition_any_null_only():
    cond = build_null_condition(
        ["email", "phone"],
        include_null=True,
        include_empty=False,
        include_whitespace=False,
        mode="ANY",
    )
    assert cond == '(("email" IS NULL) OR ("phone" IS NULL))'


def test_build_condition_all_with_empty_and_ws():
    cond = build_null_condition(
        ["email", "phone"],
        include_null=True,
        include_empty=True,
        include_whitespace=True,
        mode="ALL",
    )
    assert cond == (
        '(("email" IS NULL OR "email" = \'\' OR regexp_full_match("email", \'[[:space:]]+\'))'
        " AND "
        '("phone" IS NULL OR "phone" = \'\' OR regexp_full_match("phone", \'[[:space:]]+\')))'
    )


def test_build_condition_no_columns():
    assert (
        build_null_condition(
            [], include_null=True, include_empty=False, include_whitespace=False, mode="ANY"
        )
        is None
    )


def test_build_condition_no_options():
    assert (
        build_null_condition(
            ["email"], include_null=False, include_empty=False, include_whitespace=False, mode="ANY"
        )
        is None
    )


def _make_temp_table(catalog: DuckDBCatalog) -> TableRef:
    con = catalog.connection()
    con.execute(
        """
        CREATE OR REPLACE TEMP VIEW t AS
        SELECT CAST(v.id AS VARCHAR) AS id, v.email, v.phone
        FROM (VALUES
            (1, 'a@b.c', '555'),
            (2, NULL, '555'),
            (3, '', '555'),
            (4, '   ', '555'),
            (5, NULL, NULL),
        ) AS v(id, email, phone)
        """
    )
    return TableRef(
        name="t",
        source_path="<temp>",
        working_path="<temp>",
        columns=[ColumnInfo("id"), ColumnInfo("email"), ColumnInfo("phone")],
    )


def test_null_matching_any(qapp):
    catalog = DuckDBCatalog()
    try:
        ref = _make_temp_table(catalog)
        dlg = NullExplorerDialog(catalog, ref)
        for cb in dlg._col_checks.values():
            cb.setChecked(False)
        dlg._col_checks["id"].setChecked(True)
        dlg._col_checks["email"].setChecked(True)
        dlg._col_checks["phone"].setChecked(True)
        dlg._chk_null.setChecked(True)
        dlg._chk_empty.setChecked(True)
        dlg._chk_ws.setChecked(True)
        dlg._mode_any.setChecked(True)
        dlg._run()
        ids = sorted(r[0] for r in dlg._last_rows)
        assert ids == ["2", "3", "4", "5"]
        assert dlg._count_label.text() == "4 matching record(s)"

        # every row whose email is NULL must have a highlighted email cell
        model = dlg._table.model()
        assert model is not None
        email_col = dlg._last_columns.index("email")
        for i, row in enumerate(dlg._last_rows):
            if row[1] is None:
                bg = model.data(model.index(i, email_col), role=Qt.ItemDataRole.BackgroundRole)
                assert bg is not None

        # ALL: NULL only across email/phone -> row 5 (drop id, which is never NULL)
        dlg._col_checks["id"].setChecked(False)
        dlg._chk_empty.setChecked(False)
        dlg._chk_ws.setChecked(False)
        dlg._mode_all.setChecked(True)
        dlg._run()
        rows = dlg._last_rows
        assert len(rows) == 1
        assert rows[0] == (None, None)
        assert dlg._count_label.text() == "1 matching record(s)"
    finally:
        catalog.close()
        dlg.close()


def test_checks_by_exact_roll_number(qapp, tmp_path):
    path = tmp_path / "rolls.csv"
    path.write_bytes(b'Roll Number,Note\r\n001,\r\n001,""\r\n1,NULL\r\n002,"\t"\r\n')
    catalog = DuckDBCatalog()
    try:
        dlg = NullExplorerDialog(catalog, catalog.open(str(path)))
        dlg._check.setCurrentIndex(1)
        dlg._exact.setChecked(True)
        dlg._key.setText("001")
        dlg._run()
        assert sorted(row[0] for row in dlg._last_rows) == ["001", "001"]
        dlg._key.setText("1")
        dlg._run()
        assert dlg._last_rows == []
        dlg._check.setCurrentIndex(0)
        dlg._col_checks["Roll Number"].setChecked(False)
        dlg._key.setText("001")
        dlg._run()
        assert dlg._last_rows == [("001", None)]
        dlg._chk_null.setChecked(False)
        dlg._chk_empty.setChecked(True)
        dlg._run()
        assert dlg._last_rows == [("001", "")]
        dlg._chk_empty.setChecked(False)
        dlg._chk_ws.setChecked(True)
        dlg._exact.setChecked(False)
        dlg._run()
        assert dlg._last_rows == [("\t",)]
    finally:
        catalog.close()
        dlg.close()


def test_export_includes_matches_outside_preview(qapp, tmp_path, monkeypatch):
    source = tmp_path / "rolls.csv"
    original = b'Roll,Note\n' + b'001,""\n' * 1200 + b'002,other\n'
    source.write_bytes(original)
    output = tmp_path / "matching.csv"
    errors = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(output), "CSV"))
    monkeypatch.setattr(QMessageBox, "critical", lambda _, title, message: errors.append(message))
    catalog = DuckDBCatalog()
    try:
        dlg = NullExplorerDialog(catalog, catalog.open(str(source)))
        dlg._check.setCurrentIndex(1)
        dlg._exact.setChecked(True)
        dlg._key.setText("001")
        dlg._run()
        assert len(dlg._last_rows) == 1000
        dlg._export()
        assert not errors
        assert output.read_bytes() == b'Roll,Note\n' + b'001,""\n' * 1200
        assert source.read_bytes() == original
    finally:
        catalog.close()
        dlg.close()
