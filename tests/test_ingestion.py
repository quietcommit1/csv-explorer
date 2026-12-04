"""Tests for Phase 2 CSV ingestion (streaming, DuckDB-backed)."""

from __future__ import annotations

import pytest

from csv_explorer.ingestion.detection import detect_delimiter, detect_encoding
from csv_explorer.ingestion.reader import DuckDBCatalog, IngestionError, OpenOptions


def _write_lines(path, lines, encoding="utf-8", newline=""):
    with open(path, "w", encoding=encoding, newline=newline) as handle:
        for line in lines:
            handle.write(line + "\n")


def test_detect_encoding_utf8(tmp_path):
    path = tmp_path / "a.csv"
    _write_lines(path, ["a,b,c", "1,2,3"])
    result = detect_encoding(str(path))
    assert result.encoding.lower().startswith("utf-8")


def test_detect_encoding_windows1252_fallback(tmp_path):
    path = tmp_path / "a.csv"
    with open(path, "wb") as handle:
        handle.write(b"nom,val\nCaf\xe9,5\n")
    result = detect_encoding(str(path))
    assert result.encoding.lower() in ("windows-1252", "iso-8859-1", "cp1252")


def test_detect_encoding_override(tmp_path):
    path = tmp_path / "a.csv"
    _write_lines(path, ["a,b", "1,2"])
    result = detect_encoding(str(path), user_override="utf-8")
    assert result.encoding == "utf-8"
    assert result.confidence == 1.0


def test_detect_delimiter_comma(tmp_path):
    path = tmp_path / "a.csv"
    _write_lines(path, ["a,b,c", "1,2,3", "4,5,6"])
    result = detect_delimiter(str(path))
    assert result.delimiter == ","
    assert result.column_count == 3


def test_detect_delimiter_pipe(tmp_path):
    path = tmp_path / "a.csv"
    _write_lines(path, ["a|b|c", "1|2|3"])
    result = detect_delimiter(str(path))
    assert result.delimiter == "|"


def test_detect_delimiter_tab(tmp_path):
    path = tmp_path / "a.csv"
    _write_lines(path, ["a\tb\tc", "1\t2\t3"])
    result = detect_delimiter(str(path))
    assert result.delimiter == "\t"


def test_detect_delimiter_uses_header_when_values_contain_colons(tmp_path):
    path = tmp_path / "times.csv"
    _write_lines(path, ["id,start", *[f"{i},12:15:30" for i in range(20)]])
    assert detect_delimiter(str(path)).delimiter == ","


def test_open_file_all_varchar(tmp_path):
    path = tmp_path / "people.csv"
    _write_lines(path, ["name,code", "Alice,0000123", "Bob,001.00"])
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path))
        names = [c.name for c in ref.columns]
        assert "name" in names
        assert "code" in names
        assert all(c.type == "VARCHAR" for c in ref.columns)
        rows = catalog.connection().execute(f'SELECT * FROM "{ref.name}"').fetchall()
        assert rows == [("Alice", "0000123"), ("Bob", "001.00")]
        assert catalog.row_count(ref.name) == 2
    finally:
        catalog.close()


def test_headerless(tmp_path):
    path = tmp_path / "a.csv"
    _write_lines(path, ["1,2,3", "4,5,6"])
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path), options=OpenOptions(has_header=False))
        rows = catalog.connection().execute(f'SELECT * FROM "{ref.name}"').fetchall()
        assert len(rows) == 2
    finally:
        catalog.close()


def test_leading_zeros_preserved(tmp_path):
    path = tmp_path / "a.csv"
    _write_lines(path, ["id", "0000123", "001.00"])
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path))
        rows = catalog.connection().execute(f'SELECT id FROM "{ref.name}"').fetchall()
        assert rows == [("0000123",), ("001.00",)]
    finally:
        catalog.close()


def test_quoted_embedded_delimiter(tmp_path):
    path = tmp_path / "a.csv"
    _write_lines(path, ['a,b', '"Smith, John",5', '"Doe, Jane",6'])
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path))
        rows = catalog.connection().execute(f'SELECT * FROM "{ref.name}"').fetchall()
        assert ("Smith, John", "5") in rows
        assert ("Doe, Jane", "6") in rows
    finally:
        catalog.close()


def test_multi_char_delimiter(tmp_path):
    path = tmp_path / "a.csv"
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write("a||b||c\n1||2||3\n4||5||6\n")
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path), options=OpenOptions(delimiter="||"))
        rows = catalog.connection().execute(f'SELECT * FROM "{ref.name}"').fetchall()
        assert rows == [("1", "2", "3"), ("4", "5", "6")]
    finally:
        catalog.close()


def test_windows1252_transcoded(tmp_path):
    path = tmp_path / "a.csv"
    with open(path, "wb") as handle:
        handle.write(b"nom,val\nCaf\xe9,5\n")
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path))
        rows = catalog.connection().execute(f'SELECT * FROM "{ref.name}"').fetchall()
        assert rows == [("Café", "5")]
    finally:
        catalog.close()


def test_unknown_file_raises(tmp_path):
    catalog = DuckDBCatalog()
    try:
        with pytest.raises(IngestionError):
            catalog.open(str(tmp_path / "does_not_exist.csv"))
    finally:
        catalog.close()
