"""DuckDB-backed streaming CSV ingestion.

Opened files are registered as DuckDB views over their source, so the full
dataset is never loaded into RAM (project sections 5 and 8). Every column is
exposed as VARCHAR by default (project section 7).
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Optional

import duckdb

from csv_explorer.ingestion.detection import (
    DEFAULT_ESCAPE,
    DEFAULT_QUOTE,
    EncodingResult,
    detect_delimiter,
    detect_encoding,
)
from csv_explorer.ingestion.errors import IngestionError

DEFAULT_MEMORY_LIMIT = "4GB"
_TEMP_PREFIX = "csv_explorer_"
_CHUNK = 1024 * 1024
Progress = Callable[[str, int], None]
PREVIEW_BYTES = 16 * 1024 * 1024


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def fingerprint(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def fetch_preview(cursor, limit: int) -> tuple[list[tuple], bool]:
    """Cap Python preview memory even when individual CSV records are very wide."""
    rows = []
    used = 0
    while (row := cursor.fetchone()) is not None:
        used += sys.getsizeof(row) + sum(sys.getsizeof(value) for value in row)
        if len(rows) == limit or (rows and used > PREVIEW_BYTES):
            return rows, True
        rows.append(row)
    return rows, False


@dataclass
class ColumnInfo:
    name: str
    type: str = "VARCHAR"


@dataclass
class TableRef:
    name: str
    source_path: str
    working_path: str  # file DuckDB actually reads (may be a temp transcode/normalisation)
    columns: list[ColumnInfo] = field(default_factory=list)
    row_count: Optional[int] = None
    has_header: bool = True
    delimiter: str = ","
    encoding: str = "utf-8"
    temp_files: list[str] = field(default_factory=list)
    quote: str = DEFAULT_QUOTE
    escape: str = DEFAULT_ESCAPE
    source_version: tuple[int, ...] | None = None
    _options: OpenOptions | None = field(default=None, repr=False, compare=False)

    def close(self) -> None:
        for path in self.temp_files:
            try:
                os.remove(path)
            except OSError:
                pass


@dataclass
class OpenOptions:
    encoding: Optional[str] = None
    delimiter: Optional[str] = None
    quote: str = DEFAULT_QUOTE
    escape: str = DEFAULT_ESCAPE
    has_header: Optional[bool] = None  # None -> treat first row as header


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _transcode_to_utf8(
    path: str, encoding: str, directory: str, progress: Progress | None
) -> str:
    """Transcode a non-UTF-8 source to a temp UTF-8 file, streaming in chunks."""
    codec = encoding
    if encoding.lower() in ("utf-16-le", "utf-16-be"):
        codec = "utf-16"  # honours and strips the BOM
    fd, tmp = tempfile.mkstemp(dir=directory, suffix=".utf8.csv")
    os.close(fd)
    try:
        size = max(1, os.path.getsize(path))
        if progress:
            progress("Converting a working copy to UTF-8", 0)
        last_percent = 0
        with open(path, "r", encoding=codec, newline="") as src, open(
            tmp, "w", encoding="utf-8", newline=""
        ) as dst:
            for chunk in iter(lambda: src.read(_CHUNK), ""):
                dst.write(chunk)
                percent = min(99, src.buffer.tell() * 100 // size)
                if progress and percent != last_percent:
                    last_percent = percent
                    progress("Converting a working copy to UTF-8", percent)
    except BaseException:
        os.remove(tmp)
        raise
    return tmp


def _describe(con: "duckdb.DuckDBPyConnection", name: str) -> list[ColumnInfo]:
    rows = con.execute(f'DESCRIBE "{name}"').fetchall()
    return [ColumnInfo(name=str(row[0]), type=str(row[1])) for row in rows]


class DuckDBCatalog:
    """Catalog of opened files registered as DuckDB views."""

    def __init__(self, memory_limit: str = DEFAULT_MEMORY_LIMIT):
        self._temp = tempfile.TemporaryDirectory(prefix=_TEMP_PREFIX)
        self._con = duckdb.connect(database=":memory:")
        self._con.execute(f"SET memory_limit={_sql_literal(memory_limit)}")
        self._con.execute(f"SET temp_directory={_sql_literal(self._temp.name)}")
        self._con.execute("SET autoinstall_known_extensions=false")
        self._con.execute("SET autoload_known_extensions=false")
        self._con.execute("PRAGMA threads=4")
        self._tables: dict[str, TableRef] = {}
        self._counter = 0

    def connection(self) -> "duckdb.DuckDBPyConnection":
        return self._con

    def open(
        self, path: str, options: OpenOptions | None = None, progress: Progress | None = None
    ) -> TableRef:
        options = options or OpenOptions()

        try:
            return self._open(os.path.realpath(path), options, progress)
        except Exception as exc:  # noqa: BLE001 - present actionable message
            raise IngestionError(f"Failed to ingest {path!r}: {exc}") from exc

    def _open(self, path: str, options: OpenOptions, progress: Progress | None) -> TableRef:
        source_version = fingerprint(os.stat(path))
        for ref in self._tables.values():
            if (
                os.path.normcase(ref.source_path) == os.path.normcase(path)
                and ref.source_version == source_version
                and options == ref._options
            ):
                return ref
        if progress:
            progress("Detecting encoding and delimiter", -1)
        enc_result: EncodingResult = detect_encoding(path, options.encoding)
        encoding = enc_result.encoding
        sample_encoding = "utf-16" if encoding in ("utf-16-le", "utf-16-be") else encoding
        delimiter = options.delimiter or detect_delimiter(
            path, sample_encoding, quote=options.quote
        ).delimiter
        has_header = options.has_header if options.has_header is not None else True
        while True:
            self._counter += 1
            table_name = f"t{self._counter}"
            legacy_name = f"csv_tbl_{self._counter}"
            taken = self._con.execute(
                "SELECT 1 FROM information_schema.tables WHERE lower(table_name) IN (?, ?) LIMIT 1",
                [table_name, legacy_name],
            ).fetchone()
            if not taken:
                break
        working_path = path
        try:
            if encoding.lower() not in ("utf-8", "utf-8-sig"):
                working_path = _transcode_to_utf8(path, encoding, self._temp.name, progress)
            if progress:
                progress("Reading column names", -1)
            self._create_view(
                table_name, working_path, has_header=has_header, delimiter=delimiter,
                quote=options.quote, escape=options.escape,
            )
            columns = _describe(self._con, table_name)
            if fingerprint(os.stat(path)) != source_version:
                raise IngestionError("The source changed while opening. Open it again.")
            self._con.execute(f'CREATE VIEW "{legacy_name}" AS SELECT * FROM "{table_name}"')
        except BaseException:
            self._con.execute(f'DROP VIEW IF EXISTS "{table_name}"')
            if working_path != path:
                os.remove(working_path)
            raise
        table_ref = TableRef(
            name=table_name,
            source_path=path,
            working_path=working_path,
            columns=columns,
            has_header=has_header,
            delimiter=delimiter,
            encoding=encoding,
            temp_files=[working_path] if working_path != path else [],
            quote=options.quote,
            escape=options.escape,
            source_version=source_version,
            _options=replace(options),
        )
        self._tables[table_name] = table_ref
        return table_ref

    def _create_view(
        self,
        name: str,
        path: str,
        *,
        has_header: bool,
        delimiter: str,
        quote: str,
        escape: str,
    ) -> None:
        sql = (
            'CREATE OR REPLACE VIEW "{name}" AS '
            "SELECT * FROM read_csv_auto("
            "{path}, "
            "header = {header}, "
            "delim = {delim}, "
            "quote = {quote}, "
            "escape = {escape}, "
            "all_varchar = true, "
            "allow_quoted_nulls = false, "
            "compression = 'none', "
            "sample_size = 2048"
            ")"
        ).format(
            name=name,
            path=_sql_literal(path),
            header="true" if has_header else "false",
            delim=_sql_literal(delimiter),
            quote=_sql_literal(quote),
            escape=_sql_literal(escape),
        )
        self._con.execute(sql)

    def table(self, name: str) -> TableRef:
        ref = self.find_source(name)
        if ref is None:
            raise KeyError(f"Table not registered: {name}")
        return ref

    def names(self) -> list[str]:
        return list(self._tables)

    def find_source(self, name: str) -> TableRef | None:
        name = name.lower()
        if name.startswith("csv_tbl_"):
            name = f"t{name.removeprefix('csv_tbl_')}"
        return self._tables.get(name)

    def is_source(self, path: str) -> bool:
        if not os.path.exists(path):
            return False
        for ref in tuple(self._tables.values()):
            try:
                if os.path.samefile(path, ref.source_path):
                    return True
            except FileNotFoundError:
                continue
        return False

    def export_csv(self, sql: str, params: list[str], destination: str) -> int:
        if self.is_source(destination):
            raise ValueError("Choose a destination outside the opened source files.")
        directory = os.path.dirname(os.path.abspath(destination))
        fd, stage = tempfile.mkstemp(prefix=".csv-explorer-", suffix=".csv", dir=directory)
        os.close(fd)
        try:
            count = self._con.execute(
                f"COPY ({sql}) TO {_sql_literal(stage)} (FORMAT CSV, HEADER true)", params
            ).fetchone()[0]
            if self.is_source(destination):
                raise ValueError("The destination now points to an opened source file.")
            os.replace(stage, destination)
            return count
        finally:
            if os.path.exists(stage):
                os.remove(stage)

    def row_count(self, name: str) -> int:
        ref = self.table(name)
        if ref.row_count is None:
            ref.row_count = self._con.execute(f'SELECT COUNT(*) FROM "{ref.name}"').fetchone()[0]
        return ref.row_count

    def update_field(
        self, ref: TableRef, key_column: int, key: str, column: int, value: str, progress: Progress
    ) -> bool:
        return self.update_fields(ref, key_column, key, {column: value}, progress)

    def update_fields(
        self, ref: TableRef, key_column: int, key: str, changes: dict[int, str | None],
        progress: Progress,
    ) -> bool:
        from csv_explorer.ingestion.edit import stage_edit

        width = len(ref.columns)
        if not 0 <= key_column < width or not changes or any(
            not 0 <= column < width for column in changes
        ):
            raise ValueError("Choose a key column and a field to update.")
        # A partial preview can retain an open CSV scan. Release that result before
        # replacing the file because Windows denies replacement while it is open.
        self._con.execute("SELECT 1").fetchall()
        stage = stage_edit(ref, key_column, key, changes, progress)
        if stage is None:
            return False
        converted = None
        old_files = ref.temp_files
        transaction = False
        try:
            if old_files:
                converted = _transcode_to_utf8(str(stage), ref.encoding, self._temp.name, progress)
                self._con.execute("BEGIN TRANSACTION")
                transaction = True
                self._create_view(
                    ref.name, converted, has_header=ref.has_header, delimiter=ref.delimiter,
                    quote=ref.quote, escape=ref.escape,
                )
            progress("Replacing the original file", -1)
            if fingerprint(os.stat(ref.source_path)) != ref.source_version:
                raise ValueError("The source changed during the save. Reopen it before editing.")
            os.replace(stage, ref.source_path)
            if transaction:
                self._con.execute("COMMIT")
                transaction = False
                ref.working_path = converted
                ref.temp_files = [converted]
                converted = None
                for path in old_files:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            ref.source_version = fingerprint(os.stat(ref.source_path))
            ref.row_count = None
            return True
        finally:
            if transaction:
                self._con.execute("ROLLBACK")
            if converted:
                os.remove(converted)
            stage.unlink(missing_ok=True)

    def interrupt(self) -> None:
        """Request cancellation of the currently running query."""
        self._con.interrupt()

    def close(self) -> None:
        self._con.close()
        for ref in self._tables.values():
            ref.close()
        self._temp.cleanup()
