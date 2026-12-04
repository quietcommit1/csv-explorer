"""Regression tests for preserving the raw bytes of untouched fields."""

import codecs

import pytest

from csv_explorer.ingestion.reader import DuckDBCatalog


def _progress(*_):
    pass


@pytest.mark.parametrize(
    ("bom", "codec", "separator"),
    [
        (b"", "utf-8", ","),
        (codecs.BOM_UTF8, "utf-8", ","),
        (codecs.BOM_UTF16_BE, "utf-16-be", "\t"),
        (codecs.BOM_UTF16_LE, "utf-16-le", ";"),
        (b"", "windows-1252", "|"),
    ],
)
def test_only_selected_field_bytes_change(tmp_path, bom, codec, separator):
    path = tmp_path / "data.csv"
    contents = 'Roll{d}Value{d}Name\r\n001{d}"Old"{d}"Café\r\nline"\r\n1{d}Keep{d}" A "'
    contents = contents.format(d=separator)
    path.write_bytes(bom + contents.encode(codec))
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path))
        replacement = f'next{separator}"quoted"\nline'
        assert catalog.update_field(ref, 0, "001", 1, replacement, _progress)
        updated = contents.replace('"Old"', f'"next{separator}""quoted""\nline"')
        assert path.read_bytes() == bom + updated.encode(codec)
        rows = catalog.connection().execute(f'SELECT * FROM "{ref.name}"').fetchall()
        assert rows == [("001", replacement, "Café\r\nline"), ("1", "Keep", " A ")]
        assert not catalog.update_field(ref, 0, "001", 1, replacement, _progress)
        assert path.read_bytes() == bom + updated.encode(codec)
    finally:
        catalog.close()


def test_unsafe_edit_leaves_source_untouched(tmp_path):
    path = tmp_path / "data.csv"
    original = b"id,value\r\n001,old\r\n002,old\r\n001,another\r\n"
    path.write_bytes(original)
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path))
        with pytest.raises(ValueError, match="multiple"):
            catalog.update_field(ref, 0, "001", 1, "new", _progress)
        with pytest.raises(ValueError, match="No record"):
            catalog.update_field(ref, 0, "missing", 1, "new", _progress)
        assert path.read_bytes() == original
        assert list(tmp_path.iterdir()) == [path]
        path.write_bytes(original + b"003,old\r\n")
        with pytest.raises(ValueError, match="changed after opening"):
            catalog.update_field(ref, 0, "002", 1, "new", _progress)
        assert path.read_bytes() == original + b"003,old\r\n"
    finally:
        catalog.close()


def test_update_after_partially_reading_preview(tmp_path):
    path = tmp_path / "data.csv"
    original = b"id,value\r\n" + b"001,old\r\n" + b"002,same\r\n" * 100_000
    path.write_bytes(original)
    catalog = DuckDBCatalog()
    try:
        ref = catalog.open(str(path))
        con = catalog.connection()
        assert con.execute(f'SELECT * FROM "{ref.name}"').fetchone() == ("001", "old")
        assert catalog.update_field(ref, 0, "001", 1, "new", _progress)
        assert path.read_bytes() == original.replace(b"001,old", b"001,new", 1)
    finally:
        catalog.close()
