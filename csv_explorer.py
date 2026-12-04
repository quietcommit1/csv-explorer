"""CSV Explorer desktop app and Windows executable builder."""

from __future__ import annotations

import base64
import codecs
import csv
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from io import StringIO, TextIOWrapper
from pathlib import Path
from typing import Optional

import duckdb
from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QObject,
    QRect,
    QRegularExpression,
    QStringListModel,
    Qt,
    QThread,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFontDatabase,
    QIcon,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
    QStandardItem,
    QStandardItemModel,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableView,
    QTabWidget,
    QTextEdit,
    QToolBar,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

__version__ = "0.1.0"


# ── CSV format detection ──

BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


FALLBACK_ENCODING = "windows-1252"


SAMPLE_BYTES = 8192


DELIMITER_SAMPLE_BYTES = 256 * 1024


DEFAULT_DELIMITERS: tuple[str, ...] = (",", "|", "\t", ";", ":", "^", "~", "||", "|~|")


DEFAULT_QUOTE = '"'


DEFAULT_ESCAPE = '"'


@dataclass(frozen=True)
class EncodingResult:
    encoding: str
    confidence: float
    has_bom: bool


@dataclass(frozen=True)
class DelimiterResult:
    delimiter: str
    confidence: float
    column_count: int


def _read_head(path: str, size: int = SAMPLE_BYTES) -> bytes:
    with open(path, "rb") as handle:
        return handle.read(size)


def _has_bom(path: str) -> bool:
    head = _read_head(path, 4)
    return any(head.startswith(bom) for bom, _ in BOMS)


def _validate_encoding(path: str, encoding: str) -> None:
    with open(path, "rb") as handle:
        sample = handle.read(SAMPLE_BYTES)
    codecs.getincrementaldecoder(encoding)().decode(sample, final=len(sample) < SAMPLE_BYTES)


def detect_encoding(path: str, user_override: Optional[str] = None) -> EncodingResult:
    """Detect the file encoding from a head sample.

    Supports UTF-8 (with or without BOM) and UTF-16 LE/BE (via BOM), with a
    Windows-1252 fallback. The caller may supply an override, which is
    validated against a head sample.
    """
    if user_override:
        _validate_encoding(path, user_override)
        has_bom = _has_bom(path)
        if user_override == "utf-8" and has_bom:
            user_override = "utf-8-sig"
        return EncodingResult(encoding=user_override, confidence=1.0, has_bom=has_bom)

    head = _read_head(path)
    for bom, encoding in BOMS:
        if head.startswith(bom):
            return EncodingResult(encoding=encoding, confidence=1.0, has_bom=True)

    try:
        codecs.getincrementaldecoder("utf-8")().decode(head, final=len(head) < SAMPLE_BYTES)
        return EncodingResult(encoding="utf-8", confidence=0.9, has_bom=False)
    except UnicodeDecodeError:
        return EncodingResult(encoding=FALLBACK_ENCODING, confidence=0.5, has_bom=False)


def _count_outside_quotes(line: str, delim: str, quote: str) -> int:
    count = 0
    in_quote = False
    i = 0
    n = len(line)
    dlen = len(delim)
    while i < n:
        ch = line[i]
        if ch == quote:
            in_quote = not in_quote
            i += 1
            continue
        if not in_quote and dlen > 0 and line[i : i + dlen] == delim:
            count += 1
            i += dlen
            continue
        i += 1
    return count


def detect_delimiter(
    path: str,
    encoding: str = "utf-8",
    delimiters: tuple[str, ...] = DEFAULT_DELIMITERS,
    quote: str = DEFAULT_QUOTE,
    max_lines: int = 400,
) -> DelimiterResult:
    """Pick the delimiter whose occurrences are most consistent across sample
    lines. Quoted values are ignored when counting delimiter occurrences."""
    sample = _read_head(path, DELIMITER_SAMPLE_BYTES)
    complete = len(sample) < DELIMITER_SAMPLE_BYTES
    decoded = codecs.getincrementaldecoder(encoding)().decode(sample, final=complete)
    physical_lines = StringIO(decoded, newline="").readlines()
    if not complete and physical_lines and not physical_lines[-1].endswith(("\r", "\n")):
        physical_lines.pop()
    non_empty = []
    pending = []
    in_quote = False
    for line in physical_lines:
        pending.append(line)
        if quote and line.count(quote) % 2:
            in_quote = not in_quote
        if not in_quote:
            record = "".join(pending).rstrip("\r\n")
            if record.strip():
                non_empty.append(record)
            pending.clear()
            if len(non_empty) == max_lines:
                break
    best: Optional[tuple[float, str, float, int]] = None
    for delim in delimiters:
        counts = [_count_outside_quotes(line, delim, quote) for line in non_empty]
        if not counts:
            continue
        count = counts[0]
        if not count:
            continue
        consistency = counts.count(count) / len(counts)
        score = consistency ** 2 * count
        column_count = count + 1
        if best is None or score > best[0]:
            best = (score, delim, min(1.0, consistency), column_count)

    if best is None:
        return DelimiterResult(delimiter=",", confidence=0.3, column_count=1)
    _, delim, confidence, column_count = best
    return DelimiterResult(delimiter=delim, confidence=confidence, column_count=column_count)


class IngestionError(Exception):
    """Raised when a file cannot be ingested or inspected."""


# ── DuckDB catalog ──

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


# ── Format-preserving edits ──

_BOMS = {"utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff", "utf-8-sig": b"\xef\xbb\xbf"}


_ENCODINGS = {"utf-8", "utf-8-sig", "utf-16-le", "utf-16-be", "windows-1252"}


_MAX_RECORD = 2_000_000  # the default record limit of the DuckDB CSV reader


def supports_edit(ref: TableRef) -> bool:
    return (
        len(ref.delimiter) == 1
        and len(ref.quote) == 1
        and ref.escape == ref.quote
        and ref.encoding in _ENCODINGS
        and ref.source_version is not None
    )


def _record_lines(source, raw: list[str]) -> Iterator[str]:
    length = 0
    while line := source.readline(_MAX_RECORD + 1):
        if not raw:
            length = 0
        length += len(line)
        if length > _MAX_RECORD:
            raise ValueError("A record exceeds the supported CSV record size.")
        raw.append(line)
        yield line


def _replace_fields(
    raw: str, fields: list[str], changes: dict[int, str | None], ref: TableRef
) -> str:
    delim, quote = ref.delimiter, ref.quote
    q = re.escape(quote)
    d = re.escape(delim)
    field = re.compile(rf'(?:{q}(?:{q}{q}|[^{q}])*{q}|(?!{q})[^{d}\r\n]*)')
    start = 0
    copied_to = 0
    parts = []
    for index in range(len(ref.columns)):
        match = field.match(raw, start)
        if match is None:
            raise ValueError("Could not locate the original field.")
        end = match.end()
        remainder = raw[end:end + 1]
        if index < len(ref.columns) - 1 and remainder != delim:
            raise ValueError("The source record uses unsupported quoting.")
        if index in changes:
            value = changes[index]
            original = raw[start:end]
            if (None if original == "" else fields[index]) != value:
                if value is None:
                    if len(fields) == 1:
                        raise ValueError("A NULL-only record would be read as a blank line.")
                    value = ""
                elif (
                    original.startswith(quote)
                    or not value
                    or any(char in value for char in (delim, quote, "\r", "\n", "\ufeff"))
                ):
                    value = quote + value.replace(quote, quote * 2) + quote
                parts.extend((raw[copied_to:start], value))
                copied_to = end
        start = end + 1
    if raw[end:] not in ("", "\r", "\n", "\r\n"):
        raise ValueError("The source record uses unsupported quoting.")
    return "".join((*parts, raw[copied_to:]))


def stage_edit(
    ref: TableRef, key_column: int, key: str, changes: dict[int, str | None], progress: Progress
) -> Path | None:
    """Return a completed sibling file, or None if the matching field already has the value."""
    if not supports_edit(ref):
        raise ValueError("This encoding or delimiter is unsupported for in-place editing.")
    if not key:
        raise ValueError("Enter a nonempty key.")
    source_path = Path(ref.source_path)
    source_stat = source_path.stat()
    if fingerprint(source_stat) != ref.source_version:
        raise ValueError("The source changed after opening. Reopen it before editing.")
    codec = "utf-8" if ref.encoding == "utf-8-sig" else ref.encoding
    for value in changes.values():
        if value is not None:
            if "\0" in value:
                raise ValueError("Replacement text cannot contain NUL characters.")
            value.encode(codec)
    fd, name = tempfile.mkstemp(prefix=".csv-explorer-", suffix=".csv", dir=source_path.parent)
    stage = Path(name)
    found = changed = False
    old_limit = csv.field_size_limit(_MAX_RECORD)
    try:
        with os.fdopen(fd, "w", encoding=codec, newline="", buffering=1024 * 1024) as dst:
            with source_path.open("rb", buffering=1024 * 1024) as binary:
                bom = _BOMS.get(ref.encoding, b"")
                if binary.read(len(bom)) != bom:
                    raise ValueError("The source byte order mark changed.")
                if bom:
                    dst.write("\ufeff")
                with TextIOWrapper(binary, encoding=codec, newline="") as src:
                    raw: list[str] = []
                    reader = csv.reader(
                        _record_lines(src, raw), delimiter=ref.delimiter,
                        quotechar=ref.quote, strict=True,
                    )
                    progress("Checking the key and writing a temporary copy", 0)
                    last_percent = 0
                    header = ref.has_header
                    for number, fields in enumerate(reader, 1):
                        if fields:
                            if len(fields) != len(ref.columns):
                                raise ValueError(
                                    f"Record {number:,} has an unexpected field count."
                                )
                            if header:
                                header = False
                            elif fields[key_column] == key:
                                if found:
                                    raise ValueError(
                                        "The key matches multiple records. Save canceled."
                                    )
                                found = True
                                original = "".join(raw)
                                updated = _replace_fields(original, fields, changes, ref)
                                if original != updated:
                                    if len(updated.encode("utf-8")) > _MAX_RECORD:
                                        raise ValueError(
                                            "The updated record exceeds the CSV record limit."
                                        )
                                    raw[:] = [updated]
                                    changed = True
                        for line in raw:
                            dst.write(line)
                        raw.clear()
                        if number % 8192 == 0:
                            percent = min(99, src.buffer.tell() * 100 // source_stat.st_size)
                            if percent > last_percent:
                                last_percent = percent
                                progress("Checking the key and writing a temporary copy", percent)
                    if not found:
                        raise ValueError("No record matches that exact key.")
            if changed:
                dst.flush()
                os.fsync(dst.fileno())
        if changed:
            os.chmod(stage, stat.S_IMODE(source_stat.st_mode))
            return stage
    except BaseException:
        stage.unlink()
        raise
    finally:
        csv.field_size_limit(old_limit)
    stage.unlink()
    return None


# ── SQL UPDATE parsing ──

_IGNORED = re.compile(r"(?:\s|--[^\r\n]*|/\*.*?\*/)*", re.DOTALL)


_IDENTIFIER = r'(?:"(?:[^"]|"")*"|[^\W\d]\w*)'


_VALUE = r"(?:'(?:[^']|'')*'|NULL\b)"


_TARGET = re.compile(rf"UPDATE\b{_IGNORED.pattern}({_IDENTIFIER})", re.IGNORECASE | re.DOTALL)


_ASSIGNMENT = re.compile(
    rf"({_IDENTIFIER}){_IGNORED.pattern}={_IGNORED.pattern}({_VALUE})", re.IGNORECASE | re.DOTALL
)


_WHERE = re.compile(r"WHERE\b", re.IGNORECASE)


_SET = re.compile(r"SET\b", re.IGNORECASE)


def _identifier(token):
    return token[1:-1].replace('""', '"') if token.startswith('"') else token


def target(sql: str) -> tuple[str, int] | None:
    match = _TARGET.match(sql, _IGNORED.match(sql).end())
    if match:
        return _identifier(match[1]), match.end()
    return None


def parse_update(sql, position, columns):
    """Return an exact key and the replacement values, resolved to column indexes."""
    example = "Use UPDATE t1 SET field = 'value', other = NULL WHERE id = '001';"

    def skip(position):
        return _IGNORED.match(sql, position).end()

    def assignment(position):
        match = _ASSIGNMENT.match(sql, skip(position))
        if not match:
            raise ValueError(example)
        name = _identifier(match[1])
        index = next(
            (i for i, column in enumerate(columns)
             if re.fullmatch(re.escape(name), column.name, re.IGNORECASE | re.ASCII)),
            None,
        )
        if index is None:
            raise ValueError(f"Unknown column {name!r}.")
        token = match[2]
        value = token[1:-1].replace("''", "'") if token.startswith("'") else None
        return index, value, skip(match.end())

    start = _SET.match(sql, skip(position))
    if not start:
        raise ValueError(example)
    position = start.end()
    changes = {}
    while True:
        index, value, position = assignment(position)
        if index in changes:
            raise ValueError(f"Column {columns[index].name!r} appears more than once in SET.")
        changes[index] = value
        if sql[position:position + 1] != ",":
            break
        position += 1

    where = _WHERE.match(sql, position)
    if not where:
        raise ValueError(example)
    key_column, key, position = assignment(where.end())
    if sql[position:position + 1] == ";":
        position = skip(position + 1)
    if position != len(sql) or not key:
        raise ValueError("Use one WHERE equality with a nonempty quoted key. " + example)
    return key_column, key, changes


# ── Background jobs ──

class _Worker(QObject):
    progress = Signal(str, int)
    finished = Signal(object, object)

    @Slot(object)
    def run(self, operation):
        try:
            result = operation(self.progress.emit)
        except Exception as exc:
            self.finished.emit(None, exc)
        else:
            self.finished.emit(result, None)


class Jobs(QObject):
    progress = Signal(str, int)
    idle = Signal()
    _run = Signal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self._pending = []
        self._done = None
        self._thread = QThread(self)
        self._worker = _Worker()
        self._worker.moveToThread(self._thread)
        self._run.connect(self._worker.run)
        self._worker.progress.connect(self.progress)
        self._worker.finished.connect(self._finished)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.start()

    @property
    def busy(self):
        return self._done is not None

    def submit(self, label, operation, done):
        self._pending.append((label, operation, done))
        if not self.busy:
            self._start_next()

    def _start_next(self):
        if self._pending:
            label, operation, self._done = self._pending.pop(0)
            self.progress.emit(label, -1)
            self._run.emit(operation)
        else:
            self.idle.emit()

    @Slot(object, object)
    def _finished(self, result, error):
        try:
            self._done(result, error)
        finally:
            self._done = None
            self._start_next()

    def close(self):
        self._thread.quit()
        self._thread.wait()


# ── Field editing dialog ──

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
        for control in fields:
            control.setEnabled(False)
        self._progress.show()
        self._show_progress("Waiting to save", -1)

        def save(progress):
            return self._catalog.update_field(self._ref, key_column, key, column, value, progress)

        def done(changed, error):
            self._jobs.progress.disconnect(self._show_progress)
            self._busy = False
            self._progress.hide()
            for control in fields:
                control.setEnabled(True)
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


# ── Data quality checks ──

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


# ── SQL editor and completion ──

_TOKEN = re.compile(r"""--.*|/\*.*?(?:\*/|$)|'(?:[^']|'')*(?:'|$)|"(?:[^"]|"")*(?:"|$)|\w+|\S""")


_TABLE_CONTEXT = re.compile(r"\b(?:FROM|JOIN|UPDATE|INTO|TABLE)\s+$", re.IGNORECASE)


_TABLE_REFERENCE = re.compile(r'\b(?:FROM|JOIN|UPDATE|INTO)\s+"?([\w]+)"?', re.IGNORECASE)


_QUALIFIER = re.compile(r'("?[\w]+"?)\.\s*$')


_KEYWORDS = (
    "SELECT", "FROM", "WHERE", "JOIN", "AS", "AND", "OR", "GROUP BY", "ORDER BY",
    "LIMIT", "ASC", "DESC", "DISTINCT", "IS NULL", "IS NOT NULL", "COUNT", "UPDATE", "SET",
)


class _SqlHighlight(QSyntaxHighlighter):
    def __init__(self, document):
        super().__init__(document)
        words = (
            "SELECT|FROM|WHERE|AS|AND|OR|NOT|IN|IS|NULL|LIKE|ORDER|BY|GROUP|"
            "HAVING|LIMIT|OFFSET|ASC|DESC|JOIN|LEFT|RIGHT|INNER|ON|DISTINCT|"
            "WITH|UNION|ALL|UPDATE|SET|CREATE|TABLE|DROP|INSERT|INTO|VALUES|"
            "DELETE|CASE|WHEN|THEN|ELSE|END|BETWEEN|CAST|OVER|PARTITION|"
            "COPY|TRUE|FALSE|COUNT|SUM|AVG|MIN|MAX"
        )
        self._tokens = QRegularExpression(
            rf'''(--.*|/\*|\*/)|('(?:[^']|'')*')|("(?:[^"]|"")*")|'''
            rf"(\b(?:{words})\b)|(\b[0-9]+(?:\.[0-9]+)?\b)",
            QRegularExpression.PatternOption.CaseInsensitiveOption,
        )
        self._comment_close = QRegularExpression(r"\*/")
        self._colors = tuple(map(QColor, ("#8997aa", "#a8d7a5", "#ecd4a3", "#9dc4ff", "#e2b1ef")))

    def highlightBlock(self, text):
        self.setCurrentBlockState(0)
        position = 0
        if self.previousBlockState() == 1:
            position = self._comment_end(text, 0, 0)
            if self.currentBlockState():
                return
        while (match := self._tokens.match(text, position)).hasMatch():
            start, position = match.capturedStart(), match.capturedEnd()
            if match.captured() == "/*":
                position = self._comment_end(text, start, position)
                continue
            group = match.lastCapturedIndex()
            self.setFormat(start, position - start, self._colors[group - 1])

    def _comment_end(self, text, start, content):
        match = self._comment_close.match(text, content)
        if not match.hasMatch():
            self.setCurrentBlockState(1)
            end = len(text.encode("utf-16-le", errors="surrogatepass")) // 2
        else:
            end = match.capturedEnd()
        self.setFormat(start, end - start, self._colors[0])
        return end


class _LineNumbers(QWidget):
    def paintEvent(self, event):
        self.parent().paint_line_numbers(event, self)


class SqlCodeEditor(QPlainTextEdit):
    def __init__(self):
        super().__init__()
        self.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setPlaceholderText("SELECT * FROM t1 LIMIT 10;")
        self.default_table = None
        self._tables = {}
        self._suggestions = QStringListModel(self)
        self._completion = QCompleter(self._suggestions, self)
        self._completion.setWidget(self)
        self._completion.popup().setObjectName("sqlSuggestions")
        self._completion.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completion.setMaxVisibleItems(9)
        self._completion.activated[str].connect(self._insert_completion)
        self._replacements = {}
        self._prefix_length = 0
        suggest = QShortcut(QKeySequence("Ctrl+Space"), self)
        suggest.activated.connect(lambda: self._suggest(force=True))
        self._gutter = _LineNumbers(self)
        self._highlight = _SqlHighlight(self.document())
        self.blockCountChanged.connect(self._resize_gutter)
        self.updateRequest.connect(self._update_gutter)
        self.cursorPositionChanged.connect(self._highlight_line)
        self._resize_gutter()
        self._highlight_line()

    def add_source(self, ref):
        self._tables[ref.name] = [column.name for column in ref.columns]

    def keyPressEvent(self, event):
        popup = self._completion.popup()
        if popup.isVisible() and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if event.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return, Qt.Key.Key_Tab):
                name = popup.currentIndex().data() or self._completion.currentCompletion()
                popup.hide()
                if name:
                    self._insert_completion(name)
                event.accept()
                return
            if event.key() == Qt.Key.Key_Escape:
                popup.hide()
                event.accept()
                return
        super().keyPressEvent(event)
        if event.text() or event.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            self._suggest()
        else:
            popup.hide()

    def _suggest(self, force=False):
        popup = self._completion.popup()
        cursor = self.textCursor()
        if cursor.hasSelection():
            popup.hide()
            return
        start = QTextCursor(cursor)
        start.movePosition(QTextCursor.MoveOperation.StartOfBlock, QTextCursor.MoveMode.KeepAnchor)
        line = start.selectedText()
        tokens = list(_TOKEN.finditer(line))
        last = tokens[-1] if tokens and tokens[-1].end() == len(line) else None
        word = last.group() if last else ""
        if word.startswith(("'", "--", "/*")) or (
            word.startswith('"') and len(word) % 2 == 0 and word.endswith('"')
        ):
            popup.hide()
            return
        prefix = word if word.startswith('"') or word.isidentifier() else ""
        context = line[:-len(prefix)] if prefix else line
        table_only = bool(_TABLE_CONTEXT.search(context))
        qualifier = _QUALIFIER.search(context)
        if not (prefix or force or table_only or qualifier):
            popup.hide()
            return
        prefix_text = prefix[1:].replace('""', '"') if prefix.startswith('"') else prefix
        self._replacements = self._matches(table_only, qualifier)
        self._prefix_length = len(prefix.encode("utf-16-le", errors="surrogatepass")) // 2
        self._suggestions.setStringList(list(self._replacements))
        self._completion.setCompletionPrefix(prefix_text)
        if not self._completion.completionCount():
            popup.hide()
            return
        if not force and self._completion.completionCount() == 1:
            match = self._completion.currentCompletion()
            if match.casefold() == prefix_text.casefold() and not self._replacements[match]:
                popup.hide()
                return
        popup.setCurrentIndex(self._completion.completionModel().index(0, 0))
        rect = self.cursorRect()
        rect.setWidth(max(220, min(440, popup.sizeHintForColumn(0) + 28)))
        self._completion.complete(rect)

    def _matches(self, table_only, qualifier):
        if table_only:
            return dict.fromkeys(self._tables, None)
        if qualifier:
            tables = [qualifier[1].strip('"').lower()]
        else:
            tables = [
                name.lower().replace("csv_tbl_", "t", 1)
                for name in _TABLE_REFERENCE.findall(self.toPlainText())
                if name.lower().replace("csv_tbl_", "t", 1) in self._tables
            ]
            if not tables and self.default_table:
                tables = [self.default_table]
        columns = {
            name: quote_identifier(name)
            for table in dict.fromkeys(tables)
            for name in self._tables.get(table, ())
        }
        if not qualifier:
            for word in (*self._tables, *_KEYWORDS):
                columns.setdefault(word, None)
        return columns

    def _insert_completion(self, name):
        cursor = self.textCursor()
        cursor.setPosition(cursor.position() - self._prefix_length, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(self._replacements[name] or name)
        self.setTextCursor(cursor)

    def _gutter_width(self):
        return 16 + self.fontMetrics().horizontalAdvance("9" * len(str(self.blockCount())))

    def _resize_gutter(self):
        width = self._gutter_width()
        self.setViewportMargins(width, 0, 0, 0)
        rect = self.contentsRect()
        self._gutter.setGeometry(QRect(rect.left(), rect.top(), width, rect.height()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_gutter()

    def _update_gutter(self, rect, dy):
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())

    def _highlight_line(self):
        selection = QTextEdit.ExtraSelection()
        selection.format = QTextCharFormat()
        selection.format.setBackground(QColor("#283244"))
        selection.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
        selection.cursor = QTextCursor(self.textCursor())
        selection.cursor.clearSelection()
        self.setExtraSelections([selection])
        self._gutter.update()

    def paint_line_numbers(self, event, gutter):
        painter = QPainter(gutter)
        painter.fillRect(event.rect(), QColor("#20252e"))
        painter.setFont(self.font())
        block = self.firstVisibleBlock()
        current = self.textCursor().blockNumber()
        offset = self.contentOffset()
        while block.isValid():
            top = round(self.blockBoundingGeometry(block).translated(offset).top())
            if top > event.rect().bottom():
                break
            height = round(self.blockBoundingRect(block).height())
            if top + height >= event.rect().top() and block.isVisible():
                number = block.blockNumber()
                painter.setPen(QColor("#d7e6fa" if number == current else "#8997aa"))
                painter.drawText(
                    0, top, gutter.width() - 7, height,
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop, str(number + 1),
                )
            block = block.next()


# ── SQL tab and results ──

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


# ── Data grid ──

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


# ── File list ──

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


# ── Main window ──

class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"CSV Explorer v{__version__}")
        self.resize(1280, 800)

        self._catalog = DuckDBCatalog()
        self._jobs = Jobs(self)
        self._refs: list[TableRef] = []

        # ---- toolbar --------------------------------------------------
        toolbar = QToolBar("Main")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        open_act = QAction("Open file…", self)
        open_act.setShortcut(QKeySequence.StandardKey.Open)
        open_act.triggered.connect(lambda: self._open_file())
        toolbar.addAction(open_act)

        new_sql_act = QAction("New SQL query", self)
        new_sql_act.setShortcut(QKeySequence.StandardKey.New)
        new_sql_act.triggered.connect(self._add_sql_tab)
        toolbar.addAction(new_sql_act)

        # ---- centre splitter: explorer | tabs -------------------------
        splitter = QSplitter(Qt.Orientation.Horizontal)

        self.file_explorer = FileExplorer(self._catalog)
        self.file_explorer.open_requested.connect(self._open_file)
        self.file_explorer.file_opened.connect(self._show_file)
        splitter.addWidget(self.file_explorer)

        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        splitter.addWidget(self.tabs)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([240, 1040])

        container = QWidget()
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(0, 0, 0, 0)
        container_layout.addWidget(splitter)
        self.setCentralWidget(container)

        # ---- status bar ----------------------------------------------
        self._status = self.statusBar()
        self._status.showMessage("Ready")
        self._progress = QProgressBar()
        self._progress.setFixedWidth(160)
        self._progress.hide()
        self._status.addPermanentWidget(self._progress)
        self._jobs.progress.connect(self._show_progress)
        self._jobs.idle.connect(self._show_ready)

        # ---- menu bar ------------------------------------------------
        menu = self.menuBar()
        file_menu = menu.addMenu("&File")
        file_menu.addAction(open_act)
        options_act = QAction("Open with options…", self)
        options_act.triggered.connect(self._open_with_options)
        file_menu.addAction(options_act)
        exit_act = QAction("E&xit", self)
        exit_act.setShortcut(QKeySequence.StandardKey.Quit)
        exit_act.triggered.connect(self.close)
        file_menu.addAction(exit_act)

        # seed one SQL tab
        self._add_sql_tab()

    # -- file handling --------------------------------------------------
    def _open_file(self, options=None) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open CSV / delimited file",
            "",
            "Delimited text (*.csv *.tsv *.txt *.psv *.dat);;All files (*)",
        )
        if not path:
            return
        self._load_file(path, options)

    def _open_with_options(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("CSV format")
        form = QFormLayout(dialog)
        delimiter = QComboBox()
        for label, value in (
            ("Automatic", None), ("Comma", ","), ("Tab", "\t"), ("Semicolon", ";"),
            ("Pipe", "|"), ("Double pipe", "||"), ("Pipe tilde pipe", "|~|"),
        ):
            delimiter.addItem(label, value)
        encoding = QComboBox()
        encoding.addItem("Automatic", None)
        encoding.addItem("UTF-8", "utf-8")
        encoding.addItem("Windows-1252", "windows-1252")
        header = QCheckBox("First row contains column names")
        header.setChecked(True)
        form.addRow("Separator", delimiter)
        form.addRow("Encoding", encoding)
        form.addRow(header)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Open | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec():
            self._open_file(OpenOptions(
                encoding=encoding.currentData(),
                delimiter=delimiter.currentData(),
                has_header=header.isChecked(),
            ))
        dialog.deleteLater()

    def _load_file(self, path: str, options: OpenOptions | None = None) -> None:
        def done(ref, error):
            if error:
                self._status.showMessage("Open failed")
                QMessageBox.critical(self, "Open failed", str(error))
                return
            if not any(known is ref for known in self._refs):
                self._refs.append(ref)
                self.file_explorer.add_file(ref)
                for index in range(self.tabs.count()):
                    tab = self.tabs.widget(index)
                    if isinstance(tab, SqlEditorTab):
                        tab.add_source(ref)
            self._show_file(ref)
            self._show_source_query(ref)

        self._jobs.submit(
            f"Opening {Path(path).name}",
            lambda progress: self._catalog.open(path, options=options, progress=progress),
            done,
        )

    def _show_progress(self, label, percent):
        self._status.showMessage(label)
        self._progress.setRange(0, 0 if percent < 0 else 100)
        self._progress.setValue(percent)
        self._progress.show()

    def _show_ready(self):
        self._progress.hide()
        self._status.showMessage("Ready")

    def _show_file(self, ref: TableRef) -> None:
        for index in range(self.tabs.count()):
            widget = self.tabs.widget(index)
            if widget.property("table_ref") is ref:
                self.tabs.setCurrentIndex(index)
                return
        view = DataView(self._catalog, ref, self._jobs)
        view.setProperty("table_ref", ref)
        label = Path(ref.source_path).name
        index = self.tabs.addTab(view, label)
        self.tabs.setTabToolTip(index, ref.source_path)
        self.tabs.setCurrentIndex(index)

    def _close_tab(self, index: int) -> None:
        if self._jobs.busy:
            self._status.showMessage("Finish the current operation before closing.")
            return
        widget = self.tabs.widget(index)
        if widget is not None:
            self.tabs.removeTab(index)
            widget.deleteLater()

    # -- SQL ------------------------------------------------------------
    def _add_sql_tab(self) -> None:
        active = self.tabs.currentWidget()
        source = active.source if isinstance(active, SqlEditorTab) else (
            active.property("table_ref") if active is not None else None
        )
        self._create_sql_tab(source or (self._refs[-1] if self._refs else None))

    def _create_sql_tab(self, source):
        tab = SqlEditorTab(self._catalog, self._jobs, self._refs, source=source)
        tab.source_updated.connect(self._refresh_source)
        index = self.tabs.addTab(tab, f"SQL · {source.name}" if source else "SQL")
        self.tabs.setCurrentIndex(index)
        tab.setFocus()
        return tab

    def _show_source_query(self, ref):
        blank = None
        for index in range(self.tabs.count()):
            tab = self.tabs.widget(index)
            if isinstance(tab, SqlEditorTab):
                if tab.source is ref:
                    self.tabs.setCurrentIndex(index)
                    tab.setFocus()
                    return
                if blank is None and tab.is_blank():
                    blank = tab
        if blank is None:
            self._create_sql_tab(ref)
        else:
            blank.prepare_source(ref)
            self.tabs.setTabText(self.tabs.indexOf(blank), f"SQL · {ref.name}")
            self.tabs.setCurrentWidget(blank)
            blank.setFocus()

    def _refresh_source(self, ref: TableRef) -> None:
        for index in range(self.tabs.count()):
            view = self.tabs.widget(index)
            if isinstance(view, DataView) and view.property("table_ref") is ref:
                view.refresh()

    # -- window events --------------------------------------------------
    def closeEvent(self, event) -> None:  # noqa: ANN001
        if self._jobs.busy:
            self._status.showMessage("Finish the current operation before exiting.")
            event.ignore()
            return
        self._jobs.close()
        self._catalog.close()
        super().closeEvent(event)


# ── Theme ──

DARK_STYLESHEET = """
QWidget {
    background-color: #1e1e1e;
    color: #d4d4d4;
    selection-background-color: #243f62;
    selection-color: #ffffff;
    font-size: 13px;
}
QMainWindow {
    background-color: #1e1e1e;
}
QToolBar {
    background-color: #2d2d2d;
    border: none;
    border-bottom: 1px solid #3c3c3c;
    spacing: 4px;
    padding: 4px;
}
QToolButton {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    padding: 4px 10px;
    min-width: 70px;
}
QToolButton:hover {
    background-color: #3c3c3c;
    border-color: #569cd6;
}
QStatusBar {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border-top: 1px solid #3c3c3c;
}
QSplitter::handle {
    background-color: #3c3c3c;
}
QSplitter::handle:horizontal {
    width: 4px;
}
QSplitter::handle:vertical {
    height: 6px;
}
QSplitter::handle:hover {
    background-color: #4e80bc;
}
QMenuBar {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border-bottom: 1px solid #3c3c3c;
    padding: 2px;
}
QMenuBar::item:selected {
    background-color: #37373d;
}
QMenu {
    background-color: #252526;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
}
QMenu::item:selected {
    background-color: #37373d;
}
QTreeView {
    background-color: #252526;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    outline: none;
}
QTreeView::item {
    padding: 4px;
}
QTreeView::item:selected {
    background-color: #37373d;
}
QTreeView::branch {
    background-color: #252526;
}
QTabWidget::pane {
    border: 1px solid #3c3c3c;
    background-color: #252526;
}
QTabBar::tab {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    border-bottom: none;
    padding: 6px 14px;
    min-width: 80px;
}
QTabBar::tab:selected {
    background-color: #252526;
    border-bottom: 2px solid #569cd6;
}
QTableView {
    background-color: #252526;
    alternate-background-color: #20242b;
    color: #d4d4d4;
    gridline-color: #3c3c3c;
    border: 1px solid #3c3c3c;
    outline: none;
    selection-background-color: #37373d;
    selection-color: #ffffff;
}
QTableView::item {
    padding: 3px;
}
QTableView::item:selected {
    background-color: #37373d;
}
QHeaderView::section {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    border-right: none;
    border-bottom: none;
    padding: 5px;
    font-weight: bold;
}
QPlainTextEdit, QLineEdit {
    background-color: #1e1e1e;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    selection-background-color: #365d90;
    padding: 5px;
}
QPushButton {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    padding: 4px 14px;
    min-width: 80px;
}
QPushButton:hover {
    background-color: #3c3c3c;
    border-color: #569cd6;
}
QPushButton:pressed {
    background-color: #1f1f1f;
}
QPushButton#primaryButton:enabled {
    background-color: #2a5386;
    border-color: #4e80bc;
    color: #ffffff;
}
QPushButton#primaryButton:hover:enabled {
    background-color: #3769a2;
}
QComboBox {
    background-color: #2d2d2d;
    color: #d4d4d4;
    border: 1px solid #3c3c3c;
    padding: 3px 8px;
    min-width: 80px;
}
QComboBox QAbstractItemView {
    background-color: #252526;
    color: #d4d4d4;
    selection-background-color: #37373d;
}
QAbstractItemView#sqlSuggestions {
    background-color: #252b35;
    border: 1px solid #465366;
    selection-background-color: #365d90;
    padding: 3px;
}
QPushButton:disabled, QToolButton:disabled {
    color: #858b96;
    background: #22242a;
}
QPushButton:focus, QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus {
    border: 1px solid #77aeea;
}
QProgressBar {
    background: #20242b;
    border: 1px solid #465366;
    border-radius: 4px;
    text-align: center;
    min-height: 14px;
}
QProgressBar::chunk {
    background: #416fac;
    border-radius: 3px;
}
QLabel#datasetTitle {
    font-size: 19px;
    font-weight: bold;
}
QMessageBox {
    background-color: #252526;
    color: #d4d4d4;
}
QFileDialog {
    background-color: #252526;
    color: #d4d4d4;
}
QLabel {
    color: #d4d4d4;
    background-color: transparent;
}
"""


def apply_dark_theme(app: QApplication) -> None:
    """Apply the dark theme to the given QApplication."""
    app.setStyle("Fusion")
    app.setStyleSheet(DARK_STYLESHEET)


# ── Application and Windows packaging ──

_ICON = (
    b"AAABAAcAEBAAAAAAIAAMAwAAdgAAABgYAAAAACAAKAUAAIIDAAAgIAAAAAAgADQHAACqCAAAMDAA"
    b"AAAAIAASCgAA3g8AAEBAAAAAACAAVA0AAPAZAACAgAAAAAAgAHMYAABEJwAAAAAAAAAAIAAlKgAA"
    b"tz8AAIlQTkcNChoKAAAADUlIRFIAAAAQAAAAEAgGAAAAH/P/YQAAAtNJREFUeJyNU1tLVFEYXXuf"
    b"3cwcHSM17+OYV7xlaQaCCZJQkhA9WNBj4EME/QIfxIce+gtS0UsXpKKHMKkwCAsfsryPMmp4y0s4"
    b"jpeZc0bP2V/so4NFBX2ch8O3+da31tprM3R0cHR2yts95JsZCzZappkA2CAJhl+KcRCgQbh1I7Ow"
    b"6MODVjanZpk6bLkbvLwyO3ovurWehv8oPSllPT2v/GZve9kz1vacfIM9TwPhtUUvY2QRgYOInK3s"
    b"NxIAAwMpctCOpfnM2ubr5WJxarwpZkS80rbspKRE0dRY5wy6XRxfh4MYC0zD43ZBKkxJSgc0jVux"
    b"6I5nYWr0grBilg6ASNpIz8kHT/bDtgADQHFNFvKr6tVSxxBNAJMjI5ieGGZuxsje3dU5Yw5dpr6T"
    b"Z+uRcyIDxzMzEFoPwZefhaIyH2JGFNn+XBSV5aK6rsFREhck4vK4xvEtOImNUDL2Yha+z886ezkH"
    b"5meCMMwYdN2FzY0wuGoelIj/WDbQUqWjstiL8JaFPk3HpQYvNA14RR6cq05EeoobgdldfPmEPwGI"
    b"CLnZaSgtzMKP0B6Ggysoyc+GEMDA6BIK/FnwZXgQiWnxSzoEoH1n8ebjOAIzC4gYNsanl6FSotgO"
    b"BRZhmHs46hVYWt0G34/PIQBTEiyJqxfPoK4sFatbwJOez2hrrXUYdHUP4krTafhTNQwGN9DdO3gI"
    b"QOTEhSRJ9PaPIyO1BjtRQm2FHwvLEajDmvJchLcisG2O3v4J2Jat+ipSTGhHhCmJmO4WePhyAC/e"
    b"DUHjzJGkWDlbBIdtS0hJ2IyY8HhcRJIY11wxkVdS0bc6OxI1dzYSXIJZOxFDYTu+xJOsPDu4ebg0"
    b"jWwphVtP3E0vOPXW6TffCbSuzU10Gduh5IPRfzyjffc9SSmbmXmlt163Vz5m8ed84xEVrMxPnbfM"
    b"aAKR/CsCY5yEK9HILi55f/8am1azPwHOGziLxXr3IQAAAABJRU5ErkJggolQTkcNChoKAAAADUlI"
    b"RFIAAAAYAAAAGAgGAAAA4Hc9+AAABO9JREFUeJyNVVtsVEUY/uZyztnu9kKBlovtIkELRBKIlxBC"
    b"ghoNiRKJVGJ8UGJMeDBECCYEEzXtAxoMiUbQJ0UfhGCMPBDQB4kGiEKCvEBFa5NCbSnd0m23u9u9"
    b"nTlnfjNzll5sDfybszk7O/N983//N/Mz2GAAyL5Jx8O718pLgwAiGLd/3DPkPJCUCDtXYYgxFgGB"
    b"GMDMl30BF5LaD6feGhn4+/VSPr1ch6G8P/goOBdBLLGgf2HyoW9O7lr0CWNMg4jJjg6wzk5iz3/w"
    b"57HeqxdeyaZugrQCY7PRiaia5+wwsxmXjbmx1NrnDrRtukK0/XQnQovy0pGhXTe6Ln022n/dd2Nx"
    b"qYmYUsEsEEdKcM4syZzJEcj3i6rxgdXeg4+sf+fU3taPJBHJTfvOvZlN9WkLrjX3PBfJlsWgads1"
    b"CQ3fGYPvKzBulJ2eS1RDAjHHSzi54T6drm/Y+TXRp7KzG83lYrZFa58L4VIYatQlarBl80ZQdZ+k"
    b"CUIC3508i4FMBq7rQGs9KaPhMplJ1wMDMdKKlQu5pdfOoUVO3IZDpPnUXggyPg/X+gsAcUviOA6C"
    b"IMCqxzZh9RMM5iMdCaWUReec0Nv9F/p7e+C4blUuzVUeUko3qptZFAYBEvUNeHpLO+IJgTAAuABu"
    b"D6SwoGkxvJhZB4QhMDw0hOSK5VUHAS3LV+LU8aPIZzOTmQnHbHGajCbtRG0dvJiAXwaCIALs+v0i"
    b"JrIZ6DACLxVLuHr5V7sB85i5nstQW1cPbSZNs4CcYTXGYNwzOjZhj4expZDMppEvlACTLgGVchmc"
    b"S4xnC5P2FQLw1Wx7TxEQgXGBoJzHna5frG52IWcoj6eQ7rmIYiwiUEGIcnYYw10/Vw1k6sCgilmL"
    b"YVP9L4FhrqgQbc0NOLx/K4IwIqjxGPZ/fAY7t2/EitZGK9FYtoSDR3/Ch3u2WvuaeUaiN97/Fpf/"
    b"yCHm8LklMrsTnKMuDihtfjPEBSClQKLGQ10MMHurqBiEFKhNROfDzIsJQAg+83hMJzDjUnJkcgUc"
    b"+6EL2hAAcCXwz9AYTp/rQtP8uB0vlBRupTI48WPXFJAA0pkJONKQ0Fw1ALgpcqAxMjYBTVMLlQqR"
    b"yRUBpi1BqRLYOoxkJibvYclNkYNqkecgMOMVFWDxwnq8/dqGSCIAcQ709KWx44X1aGuNW4lGxgk3"
    b"B9PY8+qGSCINK9GV67fQd3sUNa6YuwZG/3yhjGwxqocpqO8CK5JNCLTGeMmcFaDsK7Qta0Y+cqkl"
    b"8R0gVyhbjBk1CPzoVGgixDwXvQNpfPH9JbQ/uwZKmVbBsO2ZtTB31NDIXURg++ZHkc4UrN6uQzhz"
    b"vhvdN4YQ8xwEyp8i8OYjMJ0nchHBcQQ+P3Eex05ftt6+O26ukul3tB2rHiqtCdmJEmLGEXeDMeIx"
    b"hLJ9He5ciDcMcu7UGlkMTKLGtTL8b3eZI8waQ0SmTXJJXrw+teEpDPLHGVMLk21f1jcv48ovKsa4"
    b"UYsE5yTE/T9mjVmrKkVV15TkTa2rvnqZsZLs6CD+wm4cee9A25ME2pob7gPp2d0M9xGMCzZvycPe"
    b"ouTKsy/ubT20Lku2NdnuT0Ri25HUvtGBnh2l/GiSdDjDYfcBHni1jYNNrSuPH9i95OAaxnxzxKtl"
    b"i0jsG5Gz7zckVQUSU2a4Zzh1CA5txC3GWCWCJGYK/S8a7W+lh7L8CgAAAABJRU5ErkJggolQTkcN"
    b"ChoKAAAADUlIRFIAAAAgAAAAIAgGAAAAc3p69AAABvtJREFUeJy1V11sVMcV/mbu395dr21wjCG1"
    b"gRhIwMYpIQQlgUpVm/AAoYqU2g9ppCQtfeiP1Ieqz4jHSu1TX6pKLWppQZg0KglVEkJFCCJF5Aci"
    b"bCriYrAts078tz937+7de2emOvfurnfthdpNOqvRnZ2Zc853fuacGaCmHT6sOP7PbbEMVrtw5AiT"
    b"Sin2w9fwnbnPp/cVc+mHFISmlKzuW0ljjCvOuLQSrWMtHWvO/aQfp3cx5vcPDmqnBgZEFUBF+I9P"
    b"q96JkfE/TE/c3O3MpeB7BQDqS+rMoFs2mlZ1oL3rkU8f3LLx0O+eZx9VZLLK4Edn1bZbl4cujA1d"
    b"ai9kpwPNMMHAWISRQKzUCBUaRT8lAh9WolXfsH1vtnvH178dglCK60cAnFdK/9UvP/vL2PCldi8/"
    b"75t2wlBSgjGCcG/BUsr7al750kizDARFxx+7frHZ0M0Tv1bq0Z8DRR1HmDz6iHpuNjX2WCEzHdQK"
    b"94MAxYLXUHlaj9ux+wKss4eS0AzT8Nx0MDt1Z/O1Pz38XbysH9NpMTs9ecCZm1Jk9qpwP8Dajgew"
    b"56kdWKwo54CTL+LCxQ8hhAj3N4qU0AGKHBCtEm/dsJCbS6n0zMQBABEAz81t9D2XMfCqOkRkmTq6"
    b"HmxDICIzRvOArgPpTB6+V4RX8sGJTJW9XmMQ2qvpGgxSrAyCnBp4LvPc7HraGwKIjlm9DsQz4wr8"
    b"48NxcK4vCUPit3PvM1XhCwgr6pPmEmP/HsHnk+MwzAUQ0b4Iqr7EbIwh8H20rVmH/QMvwo7roQsq"
    b"mhGPcEhySev7nFKi6dnxON7+60lMTY7VWaKqKBoBCHx0b+2FFdPhZAMUXQnXERCBxMWz72L46nUI"
    b"IVHI05qAFKTpHZx7841wD815BaIJYJgcm7b1QQRBvX/uBYBaJbJJSJVGKTAO5HM5eF4hHFfMTWPf"
    b"L8HJputk0Jh41PJc3PRGk2Qm0zSRaOLQOQ8FKMkRSwCmacGK2YgnODildQZYNhCzbRimFc5TkJI8"
    b"orHigGlZS0x/TwAqFG5h6NonGB0dhZILGY1rDOkvUpidncGd26OQohzZnKHoOnCzabx+4nQdDa0V"
    b"nGzIsxEIffEEIfd8iW9tacWeHZ1wCyqMdKkUEjbDibfS6Opoxd6dncgXIoZ2jGFoZAZXhly8+mwn"
    b"ir4CR0RDax/fmMLfzt9FXNOwOHfqSwGw8Gw/0deNVw70IesDmgaQK5t14OK1FHb1rsfL+x9FluIK"
    b"QFIHzlwex+jdeXz/4OPIiegYV2hisREMvnMViZi5vBhgjCFf8JAuCaQzElzjUd5v4WGGzBdKyPoC"
    b"cxkZZvogyZBziggCgRlXhJYhHkQjkhyOW1xpEAK2ZaDV1CCbtLIFNDQblAU12JaOZkND0KSFFmix"
    b"gLhtQtM4WuLR/sgCWrhmW3T+sTwAUko0xU38+cwVvPPBMERAmScKKF1juD05j5ujU3j3nzcQhEHI"
    b"oHEgnStiJu2g/xfHa2qHgsYZZjMFJOJmw+qpNzK/5wfY1bsBzzzVDSe/EITJOMNvB6+gu7MN+57e"
    b"hJyrQgvEbYaPh1O48NEIXn1+N4olml8I3EufTODY+Bcw7KUnQW8EwPcltj60Fs89uRkZjwoKJRSg"
    b"xQROn7+Jnk3rcIDWSlEQNpv0NXF95C4O7tkMJyi7oEyTdQT8IKqyy4oBxoBACGR8gfkcmZ4jkBJa"
    b"K8d81kU668IREvO5KAhVMwvnw7WiDC2jUUqXEipJClHJXmYMQFG9Z7hxK4W48RhK8WoaCn176IWn"
    b"0daSgJQcCbucyaky9nShtdkGZxzxWOUuwJE0geHRVJSY2DIACCmRjFv4+/tD6OxYhYPf7IFUlFai"
    b"1N/d+UCY329P5qomJb8auoZt3eswlspV92pc4tibn+G1s1eRTFjVurAEAGO8LjLoDzH8zfH38Mc3"
    b"LocuqJRhQUUpvC8s3ILoPwUcAeF0XaopRBmniHjMaORnVQVgxZomdDOuSoWsYtCqewg1JRfyYVWt"
    b"/9rC634VBPGQYW2oKqd001aWnZgkpUK4LWs632pa3cFEUAIra0CNCElTTaOzXv6uoBNtrXDGOITv"
    b"oWn1WtbS9rW3aY7j8GG+80WcWb12w7+sxCpd+CWfNta6o3LzWXGvsziHFEGgxxL66o71E0/uN09C"
    b"Kcb7e3vZzxjzurZvfYkeDbqVMEqeGygpBL0nvoqupBS+5/pMM/SN279R7Orr+95PO5jTf6p8C668"
    b"jn7wuto9NTJ6dHriZk9uLoXgK3maAbppk9nR3rnl1rrNDx/6fT97r39QaacGmKiezMqD8ahSsfPH"
    b"MZCZntxXdNIblZQLUfk/NMa5iCWSE63t68898SxOhprXPE7rWqOnc/g6/DJ9kQwSXjvxHwurvY7u"
    b"db30AAAAAElFTkSuQmCCiVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAYAAABXAvmHAAAJ2UlEQVR4"
    b"nM1aa2xcxRX+Zu5rX9ldPxLbwTgxMdA6AVIaUIGEhDcKLRCBLaG+EeLRx4+qrdT+6cZtf1REqoRA"
    b"JYUQaKlAxEnb8BKFEiUKpEpJCE2wQxOcOI6TOC9sr713H/cx1Zm7dmzv7t0F7NAjXdk7d+bM+c6c"
    b"c+bMnAv4UCIh+PKEUPEF0fKEUNs2CMWvDyveLFjbBvDOduZ4vRh+tsWtd21EswAcu9S4z0eKCmHQ"
    b"3yBGH70OJxhjYkyRHashkP/tCyCRSPCOjg6X/n9ks7g8beL75tDQTenUYLOdy0RQwGL6SdUN04jE"
    b"j4Ti1dsCQTz31N1s5ziQDuaWBDDW4Vt/PhFW1PpHBweOPHj22CF18MQhZFPDcOwcLcYMEoMQAlzR"
    b"YISiiNfPR+0FF6Fq7oLnhY2fPP9ddnYqiHPiJBIcHR3ut/8qapzh3OvHe/Ze3bvnn8J1bUdRdM4V"
    b"hUnpaQVmCoTI8xYCwnWFbedcxji/cNEy3njpko9CscDt6+9lRyaC8EQRgrW1d3LjG20Bx0pvPbz3"
    b"nSX93e9aRiiqMUZambRq541Yfrkz5ohV13yF1vLVmz8OxSPXNnXhLLAaZOqcOrR1gnd2tjtM2GsG"
    b"Dncv6e9+xwpG4hqp5IsSnojMiZ5gOKadPPyB1X9gd0sulVlL2u/uXijRsbYNG5TO9nbnob+L1hM9"
    b"ffv2bnlRKKrGKRKhCHFemf247vR6O2McuaxpX37jN9X6lvnXr1vFtlOIVVtnt0mJzBH3obPHD3HX"
    b"sWxV0xkhn0rUlk7nKppQ17VxE5geEpLfqd4uEa1t+BGA7RIYaTohwD78w5l9+9/d3JpOnnW5ovBi"
    b"wquqigsb68HJL3znEjh6bACWZU8rCCGEq+pB3rr07oErll6woGMJM1WAidRWUZdLJednU0PgSqGN"
    b"cM4xOmrizq9fh+/cdw1ME2AFED1yXSASBl7s3IVNm99EJBKGS42VRh9RWjWMc2ZlRpA1R+oHTmE+"
    b"gG6ZJiSziNtWNuQ6FriqS0ZTkMMwNHTvP4i/vazB8fbngmgqRwlAUQR2v78PwrGRMVNT2ZUWkAGq"
    b"pkuFFQPCAOY6LhG3LVRRmwTARSX7K5nFKZi2AsMI+ApF77RQDVoX11UovJDC25aFgf6jyKRNaLru"
    b"uxrc9WQum6iRDRPjqto5WLHyLtTOqS66l41N5cU2gKIvBSLffkXeJYeGsf0fr2Ggv68siIoAuMKF"
    b"qutYvnIVqmfHYZpu3jEnMCZBOZda9MKnj+akeRBAtwAFtUfjMaxYuQovv7Ae2bQp+foRL6v9XA4N"
    b"jfNRUxtHJu1KAaid4jI9JKsR4Og9uB+vvvQcrGwGXhA712fsobFbXtmI/+x8R44BAZ/yPpt2MCsa"
    b"RGNzCywrVxaA/wrINALQDWPcTot244CZGsXJY0e9iOMTOU+fPA5F1UpGMZYP0bpOc5Ynf3h58uzQ"
    b"P56T9shmy5Gm6VDU8mckUWHoqvi0Rdr3TKfwhWyTq+XtlqX6ymRWOoAoz69CqhCATG/zjjd50bx2"
    b"smdvsxKuk2+TBj6ZDSvCDyX4VXhy8gVAzMj+ez8+gHWP9/jAAxS4UFUNG55fX2ZCG709B/H0Y4+X"
    b"5afTflNmF/cFQEuctWxc1FiDpYvnIWd5JlKwS+sMXT2nsWd/P+664VKEAqpMKQr5Aa9s68LsqgiW"
    b"XTkP2Vxpfu91HUd3zwAMXfX1B18AlLRlshYWtVyA3z58M5I2oE5xe9sBohqwdvNe7PzwCH76vVvQ"
    b"UK0g69D4yX0pum7598dY2DIXv3nIn19i3Xbs7upDMECpy2cEQEQaylk2hrIuhkddKFPisuO4YDEO"
    b"M5OTJj40YsLQwkVXiwCQNolf0nIxmCzODzGObM6qKJOtyImJEW1OikJCFEZeeker5QlJ/TgUtziA"
    b"SvmxCkNRRQBIa6QZp4hhUxtlp27eTuVv+RQC+DT8xHTtA8RI11TEDU5nhXEtjk/ocMzSgFBAl9Ej"
    b"PiuE6giXPjBVfrJ3AkX8onRqjRbnRz5g6FpFIHwBkFZJsD37j+IHa16FVSIK6RrDof5B6KqCXz3x"
    b"CgK6KjPRqURDR80M9nx0FD9c82rJqEb8untOIRTUy56t/fcBIUAHtMFkCrs+PFoytycZ0lkbnHHs"
    b"O3h83B+KkWW7GEqaeK8Mv1Q6B1UpfrCpGAA52NBoGrdc24rf/3wlhkc9QBOJQlx1jGFt5/tY8+yb"
    b"+MvvHkF9TQg5q9CEyFxuf/hJXNnahMd+cQcGk8X5VcUYfr12K9ZtfBdVsZAXmT4LgElO55KDFSZ1"
    b"1Oa4Xh5EREs+1tfXiSvkNy3ZKFG5I+RYaCxHtKp0t1SOn6hQrooAFM0aJzLhkBvPJ8N0gPefmja6"
    b"lJmTY0qT8PWjT+XEmspxuP/MuE2TiUzlnc4KLFzQgAfvXSbDn+3Q9YgnyEQis7nvjqvQWBeXY4gm"
    b"AvY0T2M5evpOQ1U/pxOPhdF9B4/hxdf34OF7voLh9NReTCZu1y9pwm1fa0Iyk7+VKMH5l/cvhS0A"
    b"Mw0EjUItx4IKXnrrv9jxwSGEg8bnC6NElNcHDR1rnn0LA2eGccf1rTDkbcHk23YCS5PJNMCHn4wo"
    b"5C/kB8jfZ3mVAVi2jbd3HsAzm/4FTfWtLE0G4LLScxJzinTE8OmNO/DCa7uga8q0F2qY3CMcjJo5"
    b"REKGVISf+bh5PUkAYRUjiqplONeK3liNtcRnBWWuQhPNBDHG5Bx0MVD0cpkucjmVPDjV05LUJmPB"
    b"NTdhwAhH+/RQlAaXhD2WfFGEYNP88HxkoDlKCUDHVS0QYXowfKZhHg5LWaiU2c6YE4xUb4vXN8P1"
    b"yjq+mpqJOp8o855AOrbtxGY3iXCsdkfHIjZK9QE+Z6E3NhBT/1jb2DJ2d4D/O2JMrsCc5stYMBZ8"
    b"kppOdW1lshZMSNatYrujNQ0vXHjZciVjJi3OK4sC54M4V+hK3W64+Co1Vl3/9jP3sDeo0Let4wZb"
    b"2kpn12pBDYGw8ePGSxYfqGterKVTw5Z35TejdVVfkv7BOTJm0q5qWKDOW3TNwKy60P0yhufJM/Z8"
    b"YfuZdvZJKB6+9ZKrbjsw7/IVWi6Tcqxs2hG0GTAmpttxWYknf0kmrGzGyZmjztxLrla/dO2dJ0JV"
    b"0VufupP1JVaDTS6zFhS6R+ZwJfLEJ8d72k727sfwyV5Y6VGKUOehZCnAuMK1QBjR2U2oa25FzdyL"
    b"3+AqHvnTfayXzH38E4jinxqcKyI/sEncmE27D6QGTy9Ljww2nhf54d2zGuHYQKR6zo7QLGX9U3ez"
    b"16RsQvAO5vOpwTgJwSYuU2KXCJ0dQZPIoCqXmbE6PYh0bytNhuejb82X2cg5eVazsW84KiZarnKf"
    b"u8wkVTL//wAKE+KIuxK+HgAAAABJRU5ErkJggolQTkcNChoKAAAADUlIRFIAAABAAAAAQAgGAAAA"
    b"qmlx3gAADRtJREFUeJzlW3twVNUZ/51zz933ZhcSQxKMikhAGAcqPqgvUEelvv6ohRE1Wju2jk5n"
    b"qp3ptDqOIe1M/2inPlo7U7WlID4qlPFRpyr4QGsrFANSAUEeAUlISICETTa7e1+n8527CwHZ3Xuj"
    b"gaDfsLnc3e8753zv77wYfEJTk+QrAT5rFtDxWQvDCIDahuly5UpgFuA0N0MCTH61PUjJZja9K3CS"
    b"wMwmKWjMXnBZOYQ5S6S2dC6zC++3PSPP0gXOkQzjJRCDgxMLHGAcGUjssCU2LJ7HNpPKjjV2vwJg"
    b"TVKyZsac2U2rKmonX9hombjdSKemWbYdMLJp2KYBxk6sF0gJcE0gGI5CaNwORJMbNYEXD/Z0/vml"
    b"e2u7yGWb50OCHdstWJFWFTZjTDYuyjVC0345kEqd0bFtLXratyKbTtmObUpJvY8EYAwaFywQiWvJ"
    b"mnEUExBPju5iYL9+plE8rnCamjiam53yApB532EMty22n3Rs64fbPlqOrtYNlmPbXOg6Y1xjruZH"
    b"RAxUFk/KkI4jbcuUYHAqx04QEy68DsFw5JWOtctvXfG7a9JokhzN7AghsKMaYnOWgC+dO182Ln74"
    b"uUy67+b1KxZZuXQf10NhzsBUR3kXG5FQcEkzl5GaHrTOueIWPVFVt7KjY/31F/VPzRztDmwwcSFo"
    b"3LbIeDqbydzV8tqTBuAEND1A0sXJBIxxOI4FyzTMaVffqSdGj3lj8R3i2jlLJF86V1mBEgI/mvlb"
    b"F+bmOZLftX7FQlMxL04+5gmkdMC5BqEH9U/eWWwapjn71kXGz4lHEsKRFiBdv5/zx65oIJbcsvWj"
    b"FbV7t62TejjKT0bmj7YEy8jIxJgznCmX3mQwy2547keR9qYmsOZm5ihJzJwPjfwiWFF5Ry4zUNfV"
    b"+oktQhFPzJPLkd/5+RxvSxCBMOvpbJX9vfvCIhz5CVWKVM2i4ALvzYdNARBS3rln61rpODYNtWzj"
    b"xIxtO7Bt2/PHsty65PjKQYIzzts3r5Kmmbnl+ifbI+81M4t4FqpQYMy57Rk5zhjon9rT/hkTQuck"
    b"uXJgGCZisSg0zjznBWK8v39A/V/TuCpkhhsoc2lC5we7PndMw6gbFa87F8AHlPHEpvlgaKbBYKrt"
    b"SEFFDtc0rTQTDLmcgZmXno/vXDUDpulNpTSQgM7QuqsTzzz/KizLOn4uwTmlRsfIDrBoPDGdBDCq"
    b"p4WLUU+1kBvYYGhQ5a1tSi50oIQF0KAdx8HkieNRf2oU6QHVfnmgspUD8diZiMei2H+gF7qu5WsL"
    b"/6CoPNK6NYyDTH8vS1bVTqTvtuyZLg/N8JiDmGMaqkHSSalmqaFAQMfSl5ejdeekPAPeLEDXGbbt"
    b"aEfn3i4EdB2mYXhi4JhMcQZNc1nwKkTbyBGLscK7ODQ4Bsd7ZKJoDuzd24XlK/sQCoc9F4eEJoSG"
    b"6tq6L1FQ0pSfwcxlkertBdc0CEEzYA8NqrR1eA4r/HZN5m9ZJkLhKC66cjZOG98AXQ/6G770bLml"
    b"WoFtGeho24WPPngPqZ790ANBZZ1+QPjCVmnPVsxf8915qK6tRC4LlCsXSDN+g115GkZVHsZPakB1"
    b"zVi8vuwFpHr3QwjdV0zhvrVvmph+8eWorqtEus8uq0niQQ+Qr3rsJB8oiUYF1hLtU98DaRvxZBQz"
    b"Zl0zpGDKvaMy2JaFeCKJ+nETkMtQbi1OToMRAujZ141/PL8YH/37fSWEUoNUQTII7NiyCS8vXqCe"
    b"9F6KhjJ2NiNRc2o9Kk+pUQryY23cKyK1SaVxKByBHgjkpw+lO2IcyGWz2LV9M7o795SNscQoab2v"
    b"twetWz9VT3r3olkSbjgaU+nZD3Bf2D7STQFIG4FgGLque6bRhEAwGFbP4RzbkAQwFKDI7GdwanXH"
    b"J81QQQyFyMvAXCaOxHW/Kx0DBuMMfi9PhyGB8EvgmrSXqo/wAF0PuNUl44qOqrdiscCxNUVTKGro"
    b"STS2pYFrpfsiD6M+hlUALJ8G9+xqK4urInqAYd/ebrVsncsOoH1nGyyreH5XJXaQI9V7AELX1bOt"
    b"tQ1GjorUchmHwchlfNcbwteUUtPQl+rFsmcXeKRxy95YNIyuzj14ceECD5kACAV1xOIJbPx4LVpW"
    b"r/ZUoRNdNBrKZyj51QuA0UTCkYiEgzj/nHGeRqRpDAf7stiwbQ8qE1F8e9qZcGy3jj82iYQuGHZ3"
    b"HsSOtm6cWV+N+poEzBJWU+iLawybd+xFb98AbZB4jgnCj/mbloUxlRX408PfK4tP6TgeBv61rhM3"
    b"3fcULv7WeCz41U1IZwFehBfbBkZHgEf/tgYPPPoy7r/9Stx/8/k4MODm+aJ9kfZDwPcf+jveX7MV"
    b"epTmBHJ4gqCUEgPZ8o07DhU1DDmDKjP3PZ11aXkRbdLyWjDAYZruQgk90xbROGr1qGhf+ek49XFc"
    b"0iD34pSMavojF0GJjrRfjF7S74NoWP7dpWNffkzHosM3HDi+4SD8Esi8r5YD8kfbPuyXFDvcJXSp"
    b"TP1Y4P5e8Gn36X5Xuj8Xr7BvOYwCkDRR4QyjEtxbFhBAPB+RdaFhdIQjGCyVBTgqdCAc1JXg6Fmh"
    b"cyDBy2cBDaoPvzIQXhHVWp7G0ZsawBPPryqPL4GADnzekUIkHMDuzh48+sIqmFbxFXTFdIhh1frd"
    b"SFaEsWp9Kx6DhQxljmJSy/elC6Btby8CapV5mCpBXWjY19OPh594rSw+y2smFBSorUpge1s3Hnjs"
    b"NaX9YuMjwZALJCtCqEzG8PbqLVi2Yn1+IaV8X2Mq46qKHJ5KkFEhZKNqVAz33HyZLwtY8mYLJpxW"
    b"jfsbZ3m2AGL+ygsnYsbUes8W8Mq7G7GrfT8CAY8rxPBZClu2g2RFBD++ZYbnGPD+J11Y+PKHqK8Z"
    b"hfvnzUDaLl0JUgx4DALLVnyMGVPH4b655yFleqgENaBlUzu27uxCMEgCGI7ZINz5QM9Bb1nAjDL0"
    b"pXOHrOfAgFO2EqSAl8mZSuP0TJmO6q9cJZgLuX34rYeEP3RXCKUGcwiPuZOhgumSEIhO04oLgIBw"
    b"Cr/zQzSl+2T5iddQ9hk5hhmUwPhhpjzRqFNf/LhsnPLhbFzFDUci1Z/BQM70RsMAw7SQ6c+o53DL"
    b"gHtFVFvbQkPnvhT29/ZDCHmoYjsW0MAtculYCFfMmIRzJtSpwFhyr0fFCqiAOeuis9XTzRolMoBy"
    b"FaA/bataw91tHq5CSGiK+WVvfYwHf3AJOg5QSCdT/WJupyFnMhJnnXYKXvhNIyi+ZXO0sHG41P2i"
    b"AIgRidmXTMaNl0+GYbrvx6JRO9jSzUy1lRoWvroRrW37kIiFYfvYGxCeMVUGcBCPhvDXlz7EuLpK"
    b"zJ19NrKGm76KKYkGSczT75TjvYCisanypPxebPXI3UKLBDWsWL0Ljyx6G5FQoKRVfmWrwhpneOgP"
    b"r2LNhp24buYUjE7EjstRl6PNvi89gLc+/AxL3lynlOPOBYYoAKlORXlb76fUFgwILFm+Di+98z+E"
    b"fRQeXxWQReUMW604kVV6Zp72EAaFIjHopyzX1OK6lzYUJGNhd5qbP1VyPIHcnJRAM0bSvlfNa0In"
    b"68kW3sWWhukFyu2BUBScC6Zk5AEKweZEHJlWgTcvfD9EoXiSCLbR68S6FsZnrXSPiwgb67nGnFAk"
    b"pklatfiaAW266HqIB8NROiCzlr7rGTXd4e4dG8nqt2GrHoxuTtScKW3LkEPZZhqpoA50WoaMV9Vx"
    b"Tej7LWANfb90DuioLJMzm6DRuVmhB56taziPiuqT+4DwF4DBsW27buKFCAajy55rZCl1r4gxecRR"
    b"WTO95+lILNFTObaBm0bG+TpYgav9nIxX1rJkVZ1t5XKP0Pd0wwyHSmHGJB0bfeHusfvAWVPDjBvI"
    b"VGzHoenlSLkVMhSghVLKGLY16eKbNK6Jx5+7K7SFrgaQxaPYhYnGRdarqZ7uG9a9+ReTztvTuXu/"
    b"x89ONJDiKEsY2bQ55bK5elV9Q8vu7Z9fUj3lDJN8v3BrhA8moh/o8HRn14Z5iaqaldOuvkOX0jEt"
    b"I6uC4slgDe6RfK6CnmXmzMmXzdHHnD5pY3rf7hveax6XXbrxyCsz/Chq2Yz5WPGzaemOdcuvT55y"
    b"6j8vuPFePVFdz4xc2iJBuIcd3E5G1sdVjmXmpJFNW5GKKnbedXfrNaef/d9U16dXvfTTMzqayl+a"
    b"ckEdoc8j3r7YetB2rF+k9nfH2zevRqprlzSNrD3SbpKQAIQe4pTq6iZegGT1WEPooSf+8+zrD257"
    b"49rcYJ6OoEMxOHx9Ts75fce4aHXNPVbOnpvL9J9uZAfo1DVs013vO1HXBwvVIJW3oWgSwUgUgVC0"
    b"UwT1VzLp/ieW3BXfQHjFmPd9dfaq33ZEx55ac66UmM45xks6Ye7eojthwYFz1XsWHNs5x7ps98G1"
    b"z9+b7Dk8dkp3X/IydVOT5NQYThKgsSp/9wDMV8tSsjlLwSefAraS3tWfEQCz1D9s6oYcnOK8wP8B"
    b"OZSkeqE5Y8IAAAAASUVORK5CYIKJUE5HDQoaCgAAAA1JSERSAAAAgAAAAIAIBgAAAMM+YcsAABg6"
    b"SURBVHic7V15dFzVef/d+9bZJS/CFrbB2AaDwQQbgwlNMAkJ5JySNIsMxEkTCGH5I3+06ZZusprk"
    b"nLY5SZPCSYAQ0kJDQEqbrWnhJKltCGB222DHNmDANpJtSZY0o5l5++357puRJVs2Xt6MJc37nTOa"
    b"mTeje+feb7nf/b7vfg+IESNG44Kdll6FOD39TnQw+UfUvctaor1d8G1LwA7MBGvp7RJdq9uCeg9y"
    b"MqG9XfD1AKfXq4CgowOilvNVEwYQQrBVa6Fs6IA/3o//3E9FEwYH4ZZZrAkAFBNCpPQm5mpd+a7V"
    b"q/3DP7+qXaghM7Ag6r5ZLaS9azUbGcTnfyzmuiX7Ul/4ywPfW8EYa2aMLxQi8rFMWggAXFEQeO4+"
    b"xtUeReFbwNhmprLnFs4xdnZczbzwi4K1dYGPnt+JwQCH/bA19xXneCq7kfnBJ8BwsZ5IJRUtHCnR"
    b"3XMi+/1TCAKKpoIrIVUCH3CKRV8AO5nCfqUx9aEHP29sqQoaPUehEU6ZAdo6hVIl/Or7Cxdyzv8U"
    b"gn3SSCay1LhrObCKQ741PCiKQ73MtcsoDfXyWAOMBpOSkcjOEJqZFKnsdGGmm5mZblL0RAJMAezh"
    b"sg/w/1OY8o3/uEX79ai5p4kU9WcAIVg7wDoYC9q+13emYiS/yoRYY6SSumf7KOX7vf69O9lQ725e"
    b"zh9kjlVEQGwtBBiXDBxjDBikUMj5UaAZJhLpZpGe1ipmzj03SDWfoeoJE67tQwjv10Hg/90jX0g9"
    b"S//X3h7wk9UGJ8UApIKqHd70QPlWxvnXNVNv8W0Phf4ef98bm3h/9xvMtUtgjIErqhwUG+ku3gSM"
    b"j0PzI4JACkzge1A1A9mZZ4pZC5YFTbPmMT2R4K5lecL379753Pa/ePG+S93RmrimDFAl/prv7MyK"
    b"7LxvKppxK3HtcH+P985rLyok9Z5rQ1V1SXQ5GBET/GRAwlPVDL7nyPe5lrPQumi53zzrbK6aOnPK"
    b"1lO27dz8X3fmXjsZJjghBmgXgpPK//R3B5sD03jMTJqXuWXH37drM3/7ld9JiVd1E4zxUJ3FiJgZ"
    b"ABIuIlvrokvEWUv+wNdTKdW17YOeY13XeXvT81etE+qG6q7heNo9KeIb+uNGMrGinB9y337lSW3/"
    b"ri3gqg7OlZjwdWAE0qeeXUauZR4WLr/GS02brfqOPeC51rWSCdqFuqHj+JiAnYjaH0380uCAt/2Z"
    b"X6j53j3QjFRFzceqvl4gLeu5FjQjicVXfNRvbp2vePYhJjje5YAd7x7fsPaZnpNbZ6QqxH/652q+"
    b"vxuakZAGS4zTwwS+70LVdCx+78eCplnzue/aA3Dcqx6+PfNKVWsfq4133Y9VHTxuOXGXmUmsKBeG"
    b"XCn5MfFPO2i5VRQVnutg+1M/50P73/Y1w2gOFPajzzzYk6p8iZ00A1TVyI33Dtyip3M3u2XHe3vL"
    b"k1qo9mPiTwTQ0qsoGlzHwq6XfqtYhSHPSKcuIoGVPpquY9P46B+2C97ZhuBzPxyeBUX7FgSCfW9s"
    b"Vvbt2hKu+THxJ5QmUHUDhYM9eOuVJ1Wv7Hh6KnfzDfcOfpgEmAT5hBmgbQkZnEyUHfcfzXQqV+jr"
    b"Dmirp6h6bOlPQJBAkkFIAnpg9zYebhb4v173HWFcsFU6Y9hxMwAZD8Q5a+4fOk/RzBs92wu6X3tB"
    b"cZ2S3OrFmKgQMqrYveMF7gznAyOTOa/JzN9IO7ijLQXjXtzWFe4OPD/4ayNpGvn+HtG/9zWmamYs"
    b"/RPeHtBRHDyA3r07yXVEkYWvtH1TJGg5B47UAkcygBAynr/m3uHZ4PonPdsT+954mZMHirYdMSY4"
    b"KsGkfW9s5lYhH+jpzHk8k/8gLedtnUfS+4gL7eshdbwHf00ik0yV8/3+QM8upmjx2j8ZIGgZUHUU"
    b"hw5g8MBuKOScFcEd9Jm0BQ7DkSK9HkFbW6ciEHyKvt679zXmWCVwCkrX0L1J+ip8jvpxyI/eKGAV"
    b"Ovfu3sY9y2Wca++/8a7eVhnBPcwYVMf8pxCV+H7xTK6Ii1zbRb53Nw8nMHo3L+cMvh/AD4KaZqeS"
    b"l1pReOhHb4DIpBBkDKoYHjjAysUhP9U0I2MFwWUAfiYde6BczXEYoPohZ/7leiKTLA72+qX8QYUa"
    b"i3riiBjlso10KglNi779MX1xhlLJhuM40HW9IZiAcQWuVUQ53yeyM2cACK4mBrhg5lhZG8MA1Q8D"
    b"5q+gHD5reEC4dhGc3kQ4aZL4loUrVy7DH37kSjBG7csPEDlIGjhQGB7Gw4/+L958+x2Ypo4gmNpM"
    b"QMk3lExSGOhlZwSLibDLZC7hetoNHG0JqHzIgPcQQYYH+1jg+3JrQcZFVGrfshwsWbwQn73pOvg+"
    b"UGunIvFuLmfi1ps/hW98+wEMD5eghNYRpi6EFLTS0H7uOXQUg527Z25f6oFbZxakHcDCdP0xDLB2"
    b"LQRWCXX7zvwMmb1rlWjRjPiHMbiui/PPWwBFERgu+lCV2juXCsMBpk9LYO6c2di8ZTuSSWIATG0w"
    b"Bs+2SBMIztVkwfebaSqwVmp6MXYXIIR0/W57aSjLGFtEqdulfB8LEzijnCkBTdPw+x1vwPcZEqYK"
    b"RWE1fZDWyaQV9B8sY8/eHui6NuWJLyqGoFXMM7ucF6qZTHOhLaq6+cdfAgBoCQjSymEj0etmWnsN"
    b"Q8fW7a/joR8/VjcboLcvtAEGBwsNYQNUMUJDOpPBxq7/4zJAvbgzYZp4euPL2PLqDui0C6jVRpBO"
    b"1nHIHYfjuDBNQ/Y/EXwDYgKoodPCAAQaezKZkEQpFks1Dy/TMsA5h21ZmAhgjEFR6SSQIifjdDHD"
    b"aWEAsisCz0PZLkM3TLTMmo1EKiV3A7WSy3B6T7/EoaKRXMfFYH8vyqVwR6KSf+I05FjUnQEooORY"
    b"ZSTTWSy97L04e9F5yOSmQdV4xQ5AQyDwgeJwHt2738LvN72Ivv3d0I1E5VMxNRmAiG9bJSxYfBEu"
    b"X/UBZHJpeB7geyQRE0A667wEpDJZnH/xUiw8/0Jsef4ZbNr4u/AUVY1c76eVAarEP//iFXjftR+W"
    b"hC+XgjGBm0aD7wl4Lu1SGC57/5VIprJ46je/gqrRUer6gNdrzbetspR8Ir5t01EnGngYoGlUMDo3"
    b"Kf0sDMVhH0uWX4TLrvowHLt+uRd16IXB9zykMhlcftWH4HnhhjRKwpMFHQRB5UAlRTxroz5Fpf1q"
    b"X1GCUu3KxQAXLl+GOfMXwLGtughHzRmA1JvrOFi89FJkmhJS5UVLfEDVGBJJDjPJ5TO9r4EHG0Yi"
    b"bJ8e9Dp6gzXMX7ho+ZVy3qaADcCktBimgbMXni/X/SgHRpKuaQzdu/eie/cuaLoB17HROu8ctM6b"
    b"AzciZmMM8Dwfm15+UWozAu3hz7toOVQ1upgC/VYyhs84sxXNM1pwsK8XqloprTIZGYAmznU9TG85"
    b"A5mmrFz3oxQbYgCS9u7db2Lj+sfl1rI0nMfKVddh3oI5cJwoGEDINnzXxaaNT8Aql+VVM5HAwsVL"
    b"oWnVqGI04yIXtZngmDl7Dvr294DrWk2jpTXfBdBamUimoOocrk2TGXH7cgnQZB9mMgkR+PJ99EsA"
    b"g5FIjhhnumnWJnZREZxUJjeKsSapBqhCDqSG29p6G4GEWnvt6uUVjPO8GxwxAzQ4YgZocMQM0OCI"
    b"GaDBETNAgyNmgAZH3cLBYRAl2jhA2OaRuXVVv0B1z35qEOFpu3HaOhQcitITOP6YJjUDUMhTBmnU"
    b"aJ1nQUDthp7A6oSF7mHyDJJy4zIj+FTBZRuJsT9eegYTsv8ofTbjjWlSMwDluxWGBvHcE88g8KOP"
    b"BVAwqGf3Hmh0fJ3KpGg6ena/iWfXexEFg4Rsw/M8GQiqtkevNz37JFS1eq6R1WZMNWYCtfaHExTk"
    b"Bwfw3Ibf1qwfipiRxJD6pGcKDu3etTPSPhhj0HVjRAtUg0O1IlB1TJOaAUZrASOTiT7ps9IeHTEf"
    b"8dGTBOk6zIQZbX8CcCuhYAnK6Uulo88JGGdMk5oBZEjY8zGYL0U+WdQc2V8JQ4NpaAhI48iTxw7K"
    b"tgtKPRARaoBM0hhZAojR+oeGoz82f9iYJrUGoMlyXA/zZk/D9auWRJagUQURPGEwbNyyBxs3v4lU"
    b"Qkex7GDlxfOxculclO2QIU655ApnsGwPP3n8JVhOqAVMXcNnrr8cpqGGu5uodgGHjSlh0tI2ScPB"
    b"NPe242PurCb8+ZorUJQZQdG17/lAVgO+CRXrntuBXNpE2Xawcul8fPmmFci7gKpEkG+gAAMF4Jfr"
    b"tkjNQjB0FXfe8D40Z8LfERVfHz6mZEKf3PkA4RIQ4GApQLEcSlNUoHUSOS6JUi2jLotPUGkbN8DA"
    b"ENXSPTWOE7StVBkGC/YYdUyvB/JlCGHIRNeoNNvhY6o16mIE0jiIEFQPIOpkR1XhR6h5ek/X6dhd"
    b"FAygyGPmR7YTjolujhHt0jbemGqF2BXc4IgZoMERM0CDI2aABkfMAA2OmAEaHDEDNDhiBmhwxAzQ"
    b"4KhbShh5y+QJsQijW8dqL6r+RKWN8ZoZ+1k044p6jiaMK5j86ZQSFmUwiNyvmhK6fkeD3msK9Ucu"
    b"3AiCQSo9jvzhdI36CH8LajqmSR0M8rwAg3kbJYtuZxJhONinGkMclnMocELP9P5gwcZQIQCPIhik"
    b"MAwNUzBo9HVgqFCmzFB4fnSxgPHGNGkZgOLYCUPHq6/34KNf+r6ctKgTgoifLMeXyRq248nnzsdf"
    b"wi/WbZaJFZH0x0KCFy17JJhFr2/52wdDyRe1G5OMDk4JDVCwalICsDphozWA7bhhODXCPlil3M3I"
    b"NQHkh62alDY8fEy1RLwLaHDUvkKINKI4kqZW0yWApL56TyBD12DqSvRLQPmQHUDCmU2bNV0CqmOa"
    b"tAxAKnO4ZOOKxfPx7b/8eE2MwKYsxz2PPofvPvoEZjan0TswjM9efznuuOEyDOajNQJv+ZsHkS+G"
    b"xaazKRMPfO2PkUsbkRuBo8fUnE3W1A6omwZoyhqgAphRbgPpdjPTMmGC5uiTQfR+WobKwlPWTjTb"
    b"QDAqannoOr3OZRJoymiy+llUgjremGqJOtUIIkNQVMrERdeu7wu4PpOZtKNB712f+jvqPZOPG6LS"
    b"NBmyh4OuVccVHQOMP6YpUCs4vE9RlGvasdqLrj8xcgPKI/uIflxRz9G7Id4FNDhiBmhwxAzQ4IgZ"
    b"oMERM0CDoz43jKhHJ1MMrE6TVpdtoB+Mn1ARFQ4dBeM1PValVPqovq4lvBpHAetUIYQ8Wip27elD"
    b"36CNXCbag5QEaooif32DRXkPYnoOD1YiUgh5GLSEQcoBqBRzqoWnLjxSD2x9vVuOZ1LXBwjr3SjY"
    b"15/Hq69145qV8+WR7aiIE57bh6wH8JVbr0UqYciADb2n61EcRGUywBS6Zu+84f0y56B6PDx010YX"
    b"tqX50jWgu7eEra/3yCIRtXYI1s0V/OhjL+ADK+dHWlApPAoOXL50DlatmCOjf0RzukaPyAI0ARFc"
    b"wZ03XDbCvDSMQinaCmEUVGrOctz/n1uwr7+AabnaBoLqwgCUFZRJGdjwwuv41YbX8IlrFuHAQR/a"
    b"qVZuGLMECFl7oBqZlbeJjXgNEAIYyI8lRpR2AK352TTHjrfyeOiXG2U2UD1qBNVlFyBVqKHi6/f9"
    b"D55/dT+m5xRZNCKq9a3eRqAyyhiMAhRUSiU4hgo2/upffoahYUtGUOsRD6oTAwgp8YWihTv+4VFs"
    b"3NKNlmlELCZVnF+pttlID58eFfU+vYlL4/WOjk5s2r4XaSn9UywaKG+GZGgoli18ce3D+PwfrcRN"
    b"H1mG1plJuXbLG0c3iMNASMORKoFQ6Rkfjzy2DXc//CT29+dljkGt1/3Tdu9gYgKtUlnz7h9twM9+"
    b"uxlXXjIfyy+Yh1kzsmGxpSnvNhIyJ4IypV7evgfPbHoL297YJ6uBUZWzehL/tNw9vLruN+eSGBgq"
    b"4dHHXkbX45vk2t0ot49mFWEgw49so6ZMQiaA1EvtvysDMCqOV2MQp9NNFynnjXqTjDHVhb+Kyk6Y"
    b"tqmhPVAfqWfBkXQ9ggFcDYwH0ORXa2yGEtEpBerQBTQOxMifGvcjpUvaHAF87Zi7AEEJdPl8GUzs"
    b"UXSORHaGCOvkN4poTh1ID2bgw0hlhWammefYZa7yvfTZBVsPcd4hBmBMrF0L1vXleWUhRA9XGDQj"
    b"2UgyOeUQFs42oWgG81zbUkvOO3S9Y+14DABgydpQ1IUQO8gQSOWmC8qrr4NJECNyhHc5SWRmCFXj"
    b"RNi3UuZ0Eu4wi3U8G2Dr+pABOOfPBz6DmW5iip5E4NM5u3gZmEwgoWWcI9U8M2AKuIDYct/tzL2m"
    b"WZAP3h9XA3SsR8UcNZ52S7aTSE/jiXQThH/oThkxJgeECKAaCaSaZrLABwRj6+n61pljJXmsK7iD"
    b"0e2KWPCO8Zbvld/UEibLTJsdBHRcJdYAkwZye+l7SGamIZFq5k7Jcjjw9FghP0osoH0dlK4O5gDs"
    b"v7kCzJh7XqBodMyqvh6qGKeCcAcwY+5iX0+a8F1r0+J3sq+3twseCvmxgkGrQg5hTPmhVbS8dPMZ"
    b"SnbGmfA9J14GJgmCwIOZzKF51nwy3xnnyv0dRPhVR9L7iAsdjAXEKY/cltkauPaTesJksxde4lfr"
    b"8ceY2KDyMr7roOXsJSKVm86tQrGfCfyUlvaOVYeMv2OGg7ctCRd8BeKrruOiedbZyLWcBd+1Yy0w"
    b"CaTfSGVxxvyLfK5yBuHe/ePbs32dnaDjzeK4GKBrNfPbheAP3968zi2XNugJU2ldtCzWAhMctO0j"
    b"IZ01f6lI5Kbx8nBxQDeb7qK9/+q2scbfcSeEqAq+7JQtf1rrAsxeeInw7LJUMzEmFuTNLR1LaurW"
    b"c5f5XOEcgfP3D32O9a/uGl/6CUelJNkCbZ1CefiLTS/6bvkuRVeVeUuu9HMt8+C5VswEEwhhVNEn"
    b"1z0WLPugb6QyqlUoPLu4u/ke0uRdR5F+wjGpSP9ITBA0N/8ZNain0uo5yz7oU0c+eQdje2ACIKyL"
    b"FHgu5r/n6iA9fRZzLWtAUYJPd3TAx9pK0YGj4NhizJi4oA2iazUCatCzrIHM9FZl8RXXB6pG2Svk"
    b"IYw1welCKIBCbtEXLPuQaDnrAgHBeGBbtz38haZdbZ3gcvt3DLwr9eS2UIBRg55rX+s79kBz6zl8"
    b"8Xs/FqiqDo92BlHWfYlxXCDBI7VPRt+CS64RrecuD8AUxS0P3/bInc0/uapdqGTMv2s7x9cdQEsB"
    b"Nbj63sEVqmY+ruhG89D+3f6ul36jFA72yPVHhiDqWOi4McFkpTUy+GjOz3nP1cFMknzGFc8q3vbI"
    b"bdnvX7VOqBuuZt7xtXYCqDZcZQLNNJqtQt5765Un1H27toBzBYqqh+HjmBEiBqsYe57Uuk0tZ2HB"
    b"smv89LRZCs20R5J/W/b77euE2nGcxA9bPUGQatnQwbwbvztwCU8kfqCZxiVe2fZ79/yevbPjBT48"
    b"eKDCCGH2UawRoljnQ8KTh4+cPLTPb1203DfSadWxygc9z7+z67ZM54lI/kj7J/OjqsvBR/+pN5Nu"
    b"yXxLUfVbSS05xYLft2cH69m1mRcHDsjWuaKSdqrkE1Rr+cm/J9P1lAYb2VWFc0UJHUR4OiJmJrPS"
    b"vUsevkR2uspVBqdsPRUUC7c8+qWWnVWanHCfJ/tj2zo7la7Vq2WHn/6B9RHBxD9rpnkhNWgX8v7A"
    b"gd3o272NFwb2M9cqyfCk3DEwBn6q1RunKETghzegCAJpWGt6AonsdDFjzrmiefY5IpmbqXAVRPgD"
    b"nOFr25/Zes+L913qVrXyyfR5qlUUWftaMNpqtHW+qivDZ3+Ggf2JqicvVFTAszyUi4N+eahPDA8e"
    b"YKXBA9x1LFjFIRaGl2M/wgioxjElcBLRc9ODdG6mSDa1MDOVU4xkQupLp2ztB+P3CM/53iNfzOyn"
    b"f6PA3btt9Y6FSCgwWv20tb+q6/MXXue53hcYcLWeTGUUTd5XAb4TSE1glwuUeBJF11MGgmoDmGlO"
    b"RrSiK6BcDMrksYsljzHxHOPavwWe84sq4cM5Jw/f0Z08x4MIRVAwcjyMXofW3FecA11fEXju+4UI"
    b"lgXCu4CDp7RkJmTpGCOg1ZFsKMFYnjG8Ds5fZZw/yRX27I8+a26rfk8Snly7x/DunQhqoINDRiAP"
    b"IjmRRn/Sdu/BHNfMrMK1hZ49fDpOpk1QeDBTadjl8j5zRqbn3z/OBscVrggJX0VNF+H29na+bcla"
    b"dmAr2CogOJW1qsHA2joFr8e81dcKqxiN1YSTGGNBJ3bkoY2IpTxGjBgxMC7+H6iD0Wl/VFyBAAAA"
    b"AElFTkSuQmCCiVBORw0KGgoAAAANSUhEUgAAAQAAAAEACAYAAABccqhmAAAp7ElEQVR4nO2dC5Be"
    b"VZXv/3uf1/fqTtJJOpCEJDySQACvkigPR3kJ4kBgxjsdBGdwGDUZLwRryrpz594qb0hdHZ3rWKUl"
    b"XicJysw4jJJWUDG8Rg1hJBEERJCQRAyQkEDeSff3PK99a+3znaYT8vjS73PO+lV96aTzdffZfc76"
    b"r7XXXnttgGEYhmEYhmEYhmEYhmEYhmEYhmGYlCGQFZTKzliZoUEIhZQj0mroi1c+a0afmI+VS4Q3"
    b"ylfFJJBL1ypz7pZnBT1DByYg7O5CmDZhSLgAKAEFdHVDTjgAeTxDX/qQan99517VVhEJHzMz7HRM"
    b"hHtod9h9+5Ty8YRh5eL5ftIFIZnGoJQgD79yyQLvaIZ+8A89lpczFkMYeYReACEulpZ1ceB6IQTk"
    b"6Fw0kwgUIKSEUqELFa6CEDW7VDTcSm296RR/RW+59y9ET/8vWbZWmRv3QOkIIWFikCABUKJrNWT3"
    b"Ihnou9TP4PfsqFxiF4sXupXeC6Vlvz9wPeTaSu3x6AIPCBo1QIr+X8owx0BBCAkr7+h/CQk0yjUo"
    b"pXpIGKSQq5RSvaJQXOUfQL37dtEXKVy6TJnr7gQ5nUQ8aWNfAJQSl94JY91yEYVbAP76h6pz//7e"
    b"T0oYl0nLuCj0/fZcWxF+QyFw6xSSIQw8H3qCAAgFqVTInp85CQQ5DL8vKhDCEtKgj7DyOf25RrVS"
    b"Viqs2oXit92a+3jY3rO+e1Fz2qCUoKlp9yIRYAwjxrThPw5j3eXRTfj41/e2e/ncxXbe/pswCC82"
    b"Lac9DCPPrlRA6uzRLVNKSa3g0hCk4pHLFzAsuzncRAgzM4oI7UB8/YqfmTAgO1YUGtAb/OgRM036"
    b"f6eYg1ttIAiDvSIM7mo/pe2bK68Xe+l7KaXEou5u2b1o0ZgUAjHWDb9r1cEOCesOCHWbIc1Jhu3A"
    b"q1cR353IswtIwxCxoZPh+24Nvlunu6TfumfbywjDMXkPmDGEQGT8bZOmon3SNIS+p58nu1DSH2Nh"
    b"UEpBhUEkCEAgIAxp2sJwHAReo0cYcn0YBl/73ifyj45lIRhTAtC1erUR/4LI8A1hLgXEHU6h0OHV"
    b"Gwh9l9x3qKCkIKQBwyTPDri1sr4xu1/fqBW8Z99O9O7dCWlalNCBW+3tiwYY5ngoFcK0czDtPBk5"
    b"pGGic+Y8bfRtE6eibeKp5HBg2QUEgRcJQuRclBAigDBM08lDKY+ihUdkKL723U9Yj/YtU+tHcGzk"
    b"CMSYMfyuLp1B7frqwQ7ZbtwhhFzqFAsdXrWu5/MKytDRmTZ6S4dkZPR7t29G4DewZ9smfSPcWkXf"
    b"QLpp9IqNXkr6coZpAQGoMNTPUTwFCDxX/9uy8/q5IiEoTuhEaXwn2iefBtN29DOpQh0dkJWHNB21"
    b"Cm1ChR7lEx6RYfC17zYjgsUrlLVyCfzRFoJRF4Cu1cqIEyV//p36QmWKewzTnujXDjd8KU1I09Rh"
    b"ffnALuzY9Gv90XNremoWz/G1oet7prRiM8xQICif1CcMCirwtfenSMFyCuicdS6mzDoXVq6kowPf"
    b"bURfBwSxENDCgFutPmg3wlu/u3TcPv0GrRWjJwKjKgDLlJLLhQg/9q2DV5ml0udUGHxYBSH9Yj0o"
    b"ZcaGT8bdqPTgrVdfwO7XNsKtl6GCAIZlQYjIs0dqzTAjg4iSgZEghIH2/iQGpY4pmDpnAcZPmanz"
    b"Cb73thAAkGauJHy3tk9K8Y0drz/1xXXLL/f7O8ERH8do/FAa8LwuKDL+m/+lfp1Q6kfSzBlupaeZ"
    b"VFHvMPxdr76o/07hf7wcwx6eGRsI/diSEwp8Wn0Gxk2ZialzLsD4KbP6CYGivwdCGkZ+QgGV/eU1"
    b"Yc+BW7o/N2P//BXPWM8epbBt+K98hInVrqtrtWFcc90Dpm0v9Bu1EKGi5J5JoRYp6TsM37JBohAZ"
    b"PRs+M4YjAwC+5x5FCKCnBjQXUIBvOgULCPYH9fot318ybs2yZUouv1NXIalUCsDiFc9YVL676P8d"
    b"/JDTVvhbYVhXNco9oYCQCkpnXQOvgR2bn8Gu136HRuUQGz6TGiGYNncBOqaeGS1j07OsVGDYeSPw"
    b"XV8I8cWd257+Ak0JtBAsF2GqBCDKegpv0bcO/bFZcB40pCO9Wq8PIUwybsvJ4eCu17H95V/hwM5X"
    b"QcsolNBjw2fSIASeW4dpOZg2ZwGmzr4A0rB0ErFZXKQKE9pk/VB1jf9I4YZ586IHfiREQIy08Vt5"
    b"5ydhEAgVBKECTPoF0bx+345XsOWpNbpYh6YAlFxhmLQgBG0wUnBrvZg8cx7OWnC1FoTApwhB16w3"
    b"cu1tjlshEVhzw7x5XSMiAmLEjT8MRejrIj9JvwAyeDL8fTt+r4t6ol8UGz+TToSUuqaAnv0zF1yt"
    b"C4yonoWgcvZce5s1kiIgRsf4laT5/qHd27B94wYc3LVNTwE4q89kASGEDv9pGkDTgWlz5uvl7GhP"
    b"C0ZUBMRoGD8VTpDH37T+QT1o0yLjZ6/PZAih1w2195884xzMvfi6ZvFaOKIiIEfL+DdveFCHQ2z8"
    b"TCZRUbTrFMc17eGnuvEATYFpx3G9p9ezi4VrzWuu/fHGjd1iuPpaimFb5//m/mvtYuHHxzJ+PVhJ"
    b"O3c57GeyjRASXqOKidNmY+7FC6ne+B2RwM5tT/8JcBmGutnIkEYA1A2FjP+mFT1/5LQVfxwEARs/"
    b"w5wAvcnoSPs4IhI4Zer8+6kpzrLHYYzNCEApoS/ucWDLjMovDCf3Aa9aJes3aVlv/85X2PgZpuVI"
    b"4DpQbSwQQkF6dj5vNQ4dun71bR0PDuXegSGLAMj4l18u/E1Te++38sUPeJUKXaBJyx2Hdr+uE35s"
    b"/AzTSiSwBVueegjUcIhMRajQ9Bt1324r3k/RNRk/RdsYKwJAikTGv+ib+xfaxeJCt1L2hRTUk0uv"
    b"82/f+Cud7ddbddn4GaYFEXhFvywqiiMNCALdgwym/PtlsfEPQVJQDsnOvpegblzZ8wGrrXg/KRWU"
    b"MsjOqcKPinwO7t7G2X6GaRGqh3nbdl7XRUNUNetWKgFF1xRlUz6Amo5iLEQA0fqk+D9SmqbuigII"
    b"Uq7DVIyNn2FaRvcfbEbP9JGiaYqqG5WKZ5dKC2/+p54PDsVUYFACECcjPrbi0PWmY1/qVat9835S"
    b"LlIwUjKu8GOYAfQltHI6eo7tKGpJFEgVBmFoyi/8+b+qYue5UIOZCgxcAJQS3YsQUg8/GPJ7YRAq"
    b"JagnotAbHLZvfKqpXNyOn2EGQtSDMIf9O17BXtorY1AHLGl4tVqQH1f8gFcr/3dywItXYsBRwICt"
    b"M/qhQhltcqldKOT1QRyKavxz2LH51zjw1taoqyqH/gwzYCh6FoaBrc/9HG6jHDtUs95TC4UhlpID"
    b"1s1FBxgFDEwAlBL0Q5ve/w6v5tKWfZMad9Qrh7D7tZf6WiozDDM4yK68egVvbX2x2fxWiTAMAqdY"
    b"7CAHTI54oFGAHKz3dwrFjlCX+ylBF0ctvEgEuA03wwwNus29aWHXq79r2pZJnzTdal2RAx5MFCAH"
    b"5v2F1/XVbdr764tQqs/700WSEHDozzBDB9kXtcgjB/t2FOD75IAHEwWctADQD6Hsv2yfcIddKLzD"
    b"+zdihWIYZsgghxrZ2DuiAFKHO279ds/kgUQBciBzf7wEKvS5zddz/5C9P8OMWhTgeU6p2FELxMep"
    b"AOdko4CTEoCo8kgoOa33Qjtnt4eBT1k+QSf2xO272fszzPBGAbspCigf1LYmFGTgBdRV/yO0TfjA"
    b"BITDOwVYoSxAfEFI09bJCUHHINWx57WNMCzavMDen2GGizja3vvGlijahjL8Wj2wC4Wrb1xx8Grd"
    b"i2O1Pk6vte93coU/IuiR5Q4hcJFXq+t9/pSdLB94C2690ndMF8Mww4XSJ2P17Hmjr0SYJgKGZdIG"
    b"gmvI+CccaN2uW35jPLcQIT7mlEoGnZcqhKRMJHZsegb0Me6BzjDMcG4UsnHgza36ZZgOEFIysEE7"
    b"Bm+e99LjepWu1WRgawKglKC5RddXVT4U4trA9w3qUkAen5oa0im9FAlwzT/DDD/xNvtDe7bTBiF9"
    b"NGEYeKGZczo2Tb3gKnpPqzsFW44AdAeSnpcCILg0aNDKXyjpdN69b2zWOQDKBTAMM3LJQNojQA44"
    b"SgYq3847lhDiffpNL7XWOqwlAYjVxJg+6wrTcQKFIIzbGtPZZ0lP/MUzF5GCF5MdAt9HGOhDdgjD"
    b"r3v0MF9Ikfo8tFYT0FoEEKuJCi+0Ck6eJvxSmsKtl7F32+bErv1Lak9GBzgGIcIwRJCCF40jHheT"
    b"XqQ0Qfa3Z9um2P70cqBS6kqK1Fs9Q+DEi/ZKiXl3wl/6deXsEeUL/Zo+wlwLAqlPPwVKFGQk1VoN"
    b"lmmhVMohDUcRktyHSuHgwV7k844eI+dlUoxS8H03OjyXVgNUEJqOHYTTpl8O4FGK3LuB4+7Ia6lq"
    b"h9Tkr+7eYyuV+1DgUmQRSmpWsGPLy/Dq5cRt+zWkRLlSxdlzzsRHPnwRTpt+KjwPlNVEUiEzp8un"
    b"2qwNTz+Px36+Xv/dMOMTlpk05gH2btuEqWe9h5qHiFD5vpUv5uuNxmUkAM3lwMELAFELHEcYqEKI"
    b"cfTvqG+5SNwpvrHxv+v8s/GZT/1XGAbQaAA2NVxJAWTqH73hYkyfNgWr7vmBvj/6Po32hTHDAt1f"
    b"6hUaIREGtDdP6v05rXy9bHX9XwGftouldqo9FtIQdN557743QWXASfEw5OEr1TrOnnMGPvOpj8L3"
    b"FSpVfQILAlrfCJP9Ii2mFgx79weY/+4z8Mlb/gwNlxJDo/2bZ4YDcsKB10DP3h26OAhhaHq1Bln1"
    b"X//V3XtLrdQDtJwtUhAF6ksY/2Ba+ot+MOlDMgSAhMqyTHzkwx+EYQjQTgaKCNAMn9OwAkDjsAwD"
    b"Pb0h3vNfzsC7zpuLet1N9PSGOc5BIk07lBTKkh1SOgDIBb3m0C0D6jcK0dPfk9ABH1GjwmQYP106"
    b"ZcmLxTxOmzZFh/2SiihSCt0Vw1Q4feY0+F5UMsqkDyGErgzs9xmdG3Re/kNlSATg1J0Irvn6FicU"
    b"4ZVRAVD0NXRQQdLm/wyTRkJaidNHCFFOzg9Mx8ofmn/25a1UBB5fAJQStALQlpuUgxBXBDSf1BWA"
    b"NnZv24hGPapCSoxHlBKVSg3bd+yCQyXU+uy1dKIjHl/g1dd3wLR4JSDNKwF7tr0c26KgIj0r7zhC"
    b"qivoPSfaGNTSFMCuhwoKtN3v7R9OWbOEPVQULnmej4cffQJBoECzJJoWEDQUGk2SX/E4vCBAe5vE"
    b"b367FS/8bjNyOVvXBzDpRB1mixQF0POghmYKcMz3JnBOSUZQLOSwactWfOvu+2GaAsWCPoZZLwca"
    b"MtkvymdSMnhSh4Fnn9+Kb//rD+DQ+ibbfroR77RFahTSypcmI34fQsjjl4oFvPDiJnz9m99PZSHQ"
    b"z34RFQLRog0lazn8Z45F5gQAfasBBWx+ZSu2vrY9taXAXAXInIhMCgBBm2YKedrXFKJcqaeqVqZU"
    b"KuhxsfEzJyKzAkCQkRCmQWFyOgrmVL9xMcyJyLQAxESOUh+/jKST/BEMPxQZcXQUkWkB0Geu02nG"
    b"VNSkQjTqDc6Yp5mohw1M04Rhmvre05bpLEdMmRSAuCzWbTR0b7ViqV23ND9//sWQpmQRSCna+C1g"
    b"146d2L1zu14xqVbKcHI5GIYZ1UpkLDLIlgA0dzOR4RMzz5yNU047DbNmnw/TslAs0fnrbP+phfI8"
    b"EqjXaLm0gT1vvomd217Dq1s2oufgfli2A8PI1sqJmalOqkGglwCnzzoD5y14L6bNPEMXALnNpiq1"
    b"anZDwSxBYb9pOph++izMmj0L582/CJtffA6bX3gO1UovTH3sVjYws2L81LzUdvJ4/1XX4vS5Z2mD"
    b"dxuAS6cbNbcEcy+97KBLpl0Ft6GQy+cw//2XYN67L8CTP3sYr27ZBMuyMlFElXoBIKOuVSo4fe48"
    b"fOCaa+E4Dtx6s8OBTgKy0Wc9CRwGQN0PYdk5XHH9n+L137+CtWsegGg2WE2zCMgsGP+sOefgioV/"
    b"CstytOrr5h8JLvtlhhgRPSskBF5D4Yyzz8KVC/9Mb3enFYI0PyupFQC6abHxX3n9R6O2X37k9Rnm"
    b"qIj4uQkxa87puPL6rkgEaLddSp8bmd45v6fDfm38zV55bPxM65FjqEXgiuu7dLstkdJpQCoFgBTb"
    b"zjn44Iev17JOdR5s/MxJnxtRDnDWOafjvPkXo1qpNPvupQuZzoMTQ7z/Qwth5UwO+5kBYxgGKr0h"
    b"zl+wADPOmgO3Vkvds5QqAdAdfxoNTJ05C6fPORO+Tvil64YxI42AnbPwrvf+USrzAKkSAIJmaudd"
    b"cAm1RBrtS2FSgBAC9ZrCtJnTMW3WGXDr9VQ5FZk270+h2rRZp8FrJG/er5cn5TFeyRpKusaC6I/z"
    b"51+iNxGlab9AagqB4l19p06fBTopiSq8kiYALtUkH+vZogM/ElSimqaxCL2qBEw6ZSoKbW2o9vam"
    b"JiFopums9GJ7O2addY4u8U1SWS95RbfuYs1998Bt1HUJan9oLdp2crj2xlth52y9rDlWSdNY+hMG"
    b"IXJ5gTPmnovfrH8C+WIxFduIUyMABIVnZoJP+XTdejTHPIrRJK3TR5rGEkMNY2ybjshI6ACOQnLc"
    b"5HEgb09bfM86+3wUSrT0l0xl1icuy2O8ErZnIU1jefsZA86kZ6ytTUecaSB5d+I4xF1eGGa4MFL2"
    b"jKVKANK8a4sZG6iUPWOpEgCGYU4OFgCGyTAsAAyTYVgAGCbDsAAwTIZhAWCYDMMCwDAZhgWAYTIM"
    b"CwDDZBgWAIbJMCwADJNhWAAYJsOwADBMhmEBYJgMwwLAMBmGBYBhMgwLAMNkGBYAhskwLAAMk2FS"
    b"1RacmjVGp89Q91kkhui0HNlip12MadI0loGOLUmkSgCoVTMdSuE2QsgE3Sh9mAadpNNCr32IsX2Y"
    b"RprGMtCxJYlUCACd0OLk83j5hWex5aXnoyOpkta5WQGe577jIA2CPue5LtZ8/55kjCtNYzmJsSWR"
    b"VAhA/wgg8DwkEjpM8wRRi/aaSehKnaaxDGBsSSJVAqAPbEjRoQ1Hoh+8lAwvTWNJMumRMoZhThoW"
    b"AIbJMKmaAhBJngGc6NSpJI0tTWM5kjSdDmam7dy2IFDJm1s2Vy2ME2SW/SAc+yscaRrLAMeWJFIj"
    b"AKTKtmXCtozEJZdF8/prdfeY107vaSvQ2fRjO3meprEMZGxJIxUCYBoS+w5VcNtNl+L2my7EvoOh"
    b"/lwSoAfKMIBy1cXNf3cPypW6vvY4zCQjIW9ZKuZw75dvRalgIwjGZgidprGc7NiSSioEoH8E0F6w"
    b"4XokCkjMdZsmeRd53Gg49pptJRO+PzaNJk1jGejYkkZqBCDOAfhhc36ZkAWO2INE13x86D1kMP4Y"
    b"9ZppGstgxpYkUiUARFwLlISHKqbV6+0/trE6vjSN5UiSdK2tkgw3yTDMsMACwDAZhgWAYTIMCwDD"
    b"ZBgWAIbJMCwADJNhWAAYJsOwADBMhmEBYJgMwwLAMBmGBYBhMgwLAMNkGBYAhskwLAAMk2FYABgm"
    b"w7AAMEyGYQFgmAzDAsAwGYYFgGEyDAsAw2QYFgCGyTAsAAyTYVgAGCbDsAAwTIZJ3cEgdIJL/Erb"
    b"9Y71saVpLEm/3kwKgBACpowOC03a2YCtHGaqx9W8Y2PxhJo0jWUwY0sSqREAeohcz0dP1UVvJZmn"
    b"Ax/PudD/9VbrUBi7J+qmaSwDHVvSSIUA0IGN7cU87nv4WTzws+cTd4Pic+frdReGPPzIaf3gSYl6"
    b"zcXH/8c92ljG8vjSNJaTGVtSSYUA9I8A6g0vulNJgh4kERnHibxm/N4xS5rGMoCxJY3UCEBfDsBM"
    b"0hN1OCfyKEmZ1qRtLEeSBs+fSgFI281J89jSNJYkk1wZZhhm0KQuAkhCRnmgXjFJY0vTWNIcvaRK"
    b"AJRSCAKVrMTSSSSXaLVjzCfO0jSWI+Ek4NhWZdsyYVtGopaW+i8v1erHXmOm97QVcmN+6SxNYxnI"
    b"2JJGKgSAMsr7DlVw202X4vabLsS+g8ksBLr57+5BuVLX1x6HmWQk5C1LxRzu/fKtKBXGbvFMmsZy"
    b"smNLKqkQgP4RQHvBhuuRKCARxCWmAvK40XDsNdtKJnx/bBpNmsYy0LEljdQIQJwD8MPm/DIhCxyx"
    b"B4mu+fjQe8hg/DHqNdM0lsGMLUmkSgAIepjiV1Jo9Xr7j22sji9NYzmSJF1rqyTDTTIMMyywADBM"
    b"hmEBYJgMwwLAMBmGBYBhMgwLAMNkGBYAhskwLAAMk2FYABgmw7AAMEyGYQFgmAzDAsAwGYYFgGEy"
    b"DAsAw2QYFgCGyTAsAAyTYWTaTgZimOFEpOwZk2k7GzBMepdGZsw/YypFz1gqBCAIQxTzDh58/EXs"
    b"2efDtpLZrfXINllJbJuVxrHEz1ipADy47kW8tbcXjmUm8hlLbU9AKYCG66Na91DIW0giUaPMqOnk"
    b"Ya20/TBxzSjTNBaCNCsIFcrVeqoiADNNLcF37evBYxtexpKu+diboLMBDjssA9R//vBe+gH10m/+"
    b"XxJI01j6WoIbEgd7Qjz0ny9F5xmEyROx1AoAQapsmgZ+/bvX8Jc3zIdMSJypjSIEcnkb9/7Drfph"
    b"E0c7kUoAuRw9eGM3hE7TWPpDeaViXmD98zuxe19vdPpUSoKA1AgAhWdtBQe/eHoL1j+/He9/z3T0"
    b"VhUMmhskxmvazfOnjvKfKjKuJJCmsfShgO88sB4Nz0fONhGkRAGSEyO3QGzq9/xoPaQUifAu/aFD"
    b"MuLDMg57NT+XJNIyliBQGN8m8OTzb+DJ32xFezGnnU1aSJUAxFHAht++hkd++QcUHBGdFpwQ0pQ5"
    b"T8NYFE1hpEJvxcOqH/5ShwEJufRsCkBfLsCQ+N/ffBC9VR85EoEUKTYzcnh+gFPHSXzngWew9ukt"
    b"GFfKp+5ZSqEAAI5loFxp4H9+7ScQULBMIEzZjWOGF88P0dlh4Ce/fBX//KMNmDyhCD9Jc5esCgBB"
    b"Kk21AI8+uRFLv3Q/TBmd7Jo29WaGz/gnT5B4bP2ruOPL3drwhXYl6SOVAkDQ3J9U+z82vNwnAjk7"
    b"WTkBZuSjxyBQ6Gwa/9IvdcOUEpZlpLbEPLUCECv5pPFFPLb+Zdzx5QdQrTdQLAhQDQdHA0wM2TZV"
    b"J1KU2FYU+OkTr+COL/1AG79pylRPH1MtALEITBxfwBPPbME1S/4JP9vwCtpLtE4dCQHdeHoAUirw"
    b"zDGg2x2Gqs/wO9olqrU6PvvlB7D077thmUInk9Ns/KkqBDoeFNYVcjZqdRd/839/iNWPzsJf/sl7"
    b"ccm7z0DOluitRgLgeWEq53nM4ZBhU5W4kxPIWQLb3qrj7h88h/sefQ579/fqUl8irWF/5gSAoJCf"
    b"SoUt08CTz23VRR2Xv2823nf+abjq4vORdyx0TrQgKSZK/33PJHRbDQEc6AXqjQaefuFNbHjhNZ0s"
    b"3vbmfpQKDooFJ/VeP5MCENcI0K1tKzra46996vd4bP0mrPrBU3BsE9df9i69lThD9z9T0D3PO8Az"
    b"L+3EbzdvR8MNcKCnhnFtOXSMK2rDz5LxZ04AYuIEYKno6A4v1ZqLcrWBu/79cXb+GRABquUnwZdS"
    b"oLOjpHf20S7FLJJJAYiJ1F7BMAQMSEwcXxztS2JGAJrbqzCKBpPYm2AoybQAxES5HsoIs/9nskXq"
    b"lwEZhhkOAUjKli6GSTtCDL8AiCPeG/peqnqjMUxSObotipZsu6U3OUX97evRZmiBMAjQPmkaTDsH"
    b"pbKdRGGY0SOyxbZJUw+zRb3arVR98AIghFq8Qlnf+dSksgBW2vkctd/1VehrAbBYABhm1KAlbBUG"
    b"b9tiGCgpLcstl8leV9F7Vi6GPwRTAKEEVPXtdigCAYUdKemMyjBJJvDdw6YASpF51oYgAuhHqFR7"
    b"NKuIfpCQEsIwBnK9DMMMFUJAGm+v5mshkCgWvKo5JAJwYAKaEwvj516t0ZDClGHoKydXwuSZ5yDw"
    b"PIjW8g0MwwwhYejDybehc8Y8BJ5LdhiatkUq8Itd0qstW6YkTeOP9z1OaLndXZEAjHt201q/7rra"
    b"7WuVoQMfKNfA0wCGGS0oCUjROKEEQtMxASXXPvLZOY03p+KEIXrLrvvA/DMKkKLRPNoBoe+jfeJU"
    b"WE6eRYBhRpxmAnDyVBiW07RBWhUIlRRhyxW+JxaA5kpA95IJPUKFd9vFeCUgQNvEqZCSAgIWAIYZ"
    b"6RUASsQXx3fCsvPNFQDDcqu1CkKsaGUFgDiJybtQCuKgol0UOtkQauMnESAxeOchUAzDDBdkf5ZT"
    b"QGlCpxYCbX9UEahUrdUVgJYFIFaSsFb+jlupVaQ0LVIcuoCivgBfKxLDMCND5IBNtE2cFjlgKXy7"
    b"kKMZ+re7b+usUNR+ogQgcXLpe8OoKRVWY7WJQxCuCGSYkS8AKnWc0m8KTt4fgYI62Irhn5wAxHmA"
    b"2zorUPJep5Sjz+mKwHGTT9OhSDQNYBhmpEqAx3WeBpOS8GGghDCsRqWsLL9yT6vz/5NbBaB6ACGU"
    b"EOphWg4UkDIMA5i2g85Z86LlCK4HYJgRWf/PlSZg0vTZCNxGtP7v0Po/flEwTjnQtVoZrUYBLVts"
    b"XA8w943SWtd1e6Rh0RqjIsPvnHWungaEiqMAhhlOyMlS0c/E6WdpESAxoPV/w6b1fzy8conwJhxo"
    b"3a5bd9lCqGVrlbnxXCip1F1mziSXH1Dob+eKKHVM0bUBnAxkmOGDNvpR6e+4ydPjabfeANToKe/J"
    b"G+rekwn/iZOK2ZdfhqB7kQishrrLrVYDAcOgZUHKRk6dMz+156cxzJhZ+/caGNc5Ax2nnqk3AVEu"
    b"zi7mlFLq3+75ZPueVrP/MSc3aRdC0fyivnd7rwrxKzNHByiIkC5q/JSZGDdlhr5AjgIYZuiJanAl"
    b"ps65IKoEVHqfrgwoJafCRw7bu9MiA8radS8/zzWk+jxVH8deP74w+shRAMMMk/efMkM7W/o77QS2"
    b"8nnp1evr7lsy/jFyzhShD6sA0A+gH/Tvn2p/wqvV1tEF6NO3OApgmGHjaE42cr6hkEosG+j3HdS6"
    b"Hf1guoB3RAG8HMgwQ+z93aN7/1pt3feWtK8biPcf+BSgGQXQD6YLMPM5CQG/LwronAHPrXMUwDBD"
    b"gG72o9SQe39ikK5a6QsQ0ohKhJoXNm3uApgWlQcP7rszTNYRgqr+PEycPgfjO2dGmX/At4slY7De"
    b"f1ACEEUBkHQBjd7yT8x8ng5eDXyvoZcoSK3cWi9PBxhmwAhKrsG0HJw5/0rdg5PW+6Q0RBh6ZUB8"
    b"HkoNKswelHV2v6TbD4vxou0m363vF4altw17jSqmzp6PyTPnacXiqQDDDAQ6t9LCmQuujiJqKvwR"
    b"8K1CQXrl6lfuW9z+n4tXwhyo9ycG556Xi5AuYOUS1JSvvpEfnzPoAum/6MLPWnC17lZCKsb9Ahim"
    b"dShydmtlnDr7AnQ2HSltAzCtnOVWy7XQxF1dq1cbJ1P1dzQGHZ/TBdBUwMqXvlI9UP6p6eRof2IQ"
    b"hy5aBHRkwAkBhmm924+rI2iKpEkIBASFAwGEKqswvLH70+P3A126OA+DYPATdCEUTQX+7RZRKW/v"
    b"uTHw3Lq0c5QPCGkQpF6kYm69AiG5jTjDHBed9PN15Py289Tu0y+ML1hBrfaP9y0e91O9PX8QoX/M"
    b"0GTolouQMpHzsbKuGsGNQFghtSLVIvXS+YDTzoZHIsBJQYY5OrrRR9TcY7ae9zenz0oFpuOYOsIu"
    b"jPtHMv7Bhv4xQ2aNpEZvTr3TuO+/jftpWK9/hdRKAXriIg0Dcy++DhOnzQYlCFkEGOYYxq/CyFam"
    b"z2n2+lOhtGyDjvqhCJsi7ZU7QTtxh2ROPbSZOaUEJQWredhBo3yf3Va6tt7T6wkBSxu9kNi84UHs"
    b"2/H7qIsQtxFjGBxu/Av7HCVttJOmCSmlChqNG+bubH9447kQQxH69/1oDDW0Lkm7BruUYV5T/bFd"
    b"LLAIMMzxCn1OYPxupXpD920dawZT8HMshj4Wp8Yhy5ScNw/Kf2TNDW6luibX3mYpBU8b+2EDpZwA"
    b"Lw8yWa7y849r/F6tcT0Z/1Al/d5xDRgm9LlkADZu7BbmNdceJRIQ2PLUQzoSMExb5wU4GmCygpBR"
    b"ay/K9lPCj+b8RzP+1Z8Z95BO+i0R3rBcB4aR44kACQAtcezb8Qq2PLUGusGo3j/AIsCkGKEP79Br"
    b"+7TOf1ac7dcJP4yo8evLwTBzPBGgzUKWk8PBXduwfeMG/ZH+HW0i4sIhJoUFPoEHaViYOvsCTJs9"
    b"X/89qpRVoTStETV+fU0YAY4mAo1DvQEEDGpySJ6fIgCKBCgioMMOqPGhPuuchYBJw0Eeiirjmht7"
    b"FlytC+QoCtDPt1KBtByD9CFO+I2E8etrwwgRi8DjeFyeOuO995t2bqHfqIUIQkWnGtAviXIBe3ds"
    b"wdbnfq4rBw2tiCwETDIRzQS377k67J942hycecGHmiG/GzfR9UynYEEE+71K/S9GyvP3XSNGEKWU"
    b"uPNOiOXLRXjzv9SvE0r9SJo5w6v2Uj9xfaQxGb1bq+CtV1/ArldfRKPSA8OyWQiYRBq+ADBuykzd"
    b"NXt85wyd46KzNLQiCKGKHW2ysr+8Juw5cEv352bsH46lvuNeK0aBZUrJ5UKEi1Yc/JBTKPytMKyr"
    b"3HJvPGiD9gyQ0ZPxH00IdHd07jbCjMHMPpQ6wvAvwPgps/S/yesrmvMK+LSrL/BdX0r5hdmv57+4"
    b"fLnwR9r49TVjlLh02Vpz3fLL/a6u1YZxzR8/YNn5hWTTXr1CoQ8dcyLI2A8Xgt+hXjmocwS0fBId"
    b"ksirBsxoe3uhT+ihZT19aEfnjH6GL0BNcvR7oQIIw7CLRXrv/qBev+X7S8atoenx8jtJGIamvPek"
    b"rh+jCCnevJegaErw8X/2rhZSfc7MW1c3eqpQQeArKNo+2CcE9fJB7H1jC3r2bMf+N1/VDRLo87od"
    b"aXOnIS8jMsNu8CJyPBSFUiEPvfJtdFbfHLRPno6OU8/Qz+Tbhk+n9kI4xTbpVit0gu8XGnsOfeNH"
    b"/2v6vvkrnrGeXbLAG7XxYCzQVz682jCvufbzSuF2p1iY6FXrlDntJwSR5yfD3//mVvTseQP73vi9"
    b"XkaJMqpoCkLUUCEKyeIfwcLAnLyho/n8kIePfLivnzfLLuhNbnREN3l8Mv68Pqsv0F17o/6YCKiD"
    b"l1VoEyr0IKR41K83vvr9T7f9R/+p8KiOE2OE/vOfrlUHOwxhLgXEHU6x0EFCEASeT7dEKRWtGNAU"
    b"QEZdU0iB92zbhMBv6I+kzr5Xh687E0fVznGkwElE5sSIPs8e5fMEnEK7FoH2idNQnNCJ0oQpaJs4"
    b"VYf8lp2D7zaaIqEfsIC6ecWGDykekaH42nc/YT1Kb4iy/LSdd+RD/neOdEyhxKVrYay7XPixEEgY"
    b"dwghljrFYgfVS3j13ugXTFGBoh4jOjjo8/yNao9OFPbs24HevTtBxRWRQLys1ZnmZAxzTAT0Ibdt"
    b"k6aifdI0hD4V7piYPOMc7XBoCc+08zoKoGiApgEqDBQd0U0r+tKwTLtIgqDP7TvM8PUqGCBG2+v3"
    b"Z2xag1Li0sffFoKbVvRMCg25WEB80LTtDxuWCbdaB6krbTISdEaJCmmDAd0sHbfRTYuKifQ3hFvt"
    b"1SerMszxEXpzDh13T4YeTx0pwUfQv8ngdWgghC/ob9IwDbsAat7TKJf3WPnCKj9wn/jeJ/J9hr+o"
    b"u1t2L1o0ohn+5ArAMYSA+Ph3vaullJe51conDcPutIsO/IZC4JEgBPTLjjqQKsobxAYv+iIFhjk+"
    b"qvn4NA29ifbwAmEUdZomTUOtPHXqJXFolAM/eBJKrQuq4d3dn23fE30rJbrGqOHHJMMi+oSAQv9o"
    b"3tR1lypJq/IBp634vka59yLDti8Jfb8911bUN8WrNZrqTRlbHap5CRktMxZQkaFrTx8qGHYehq2D"
    b"A7jValmpsC6FXBWooHf8lLZVK68Xe+MvXbZWmRv3QI30mv5ASJxJULJw92SI/lEBsfQh1b57Z+Ui"
    b"p1C8uF7uoS3HSwSEow9SMIx2p5TXNy95I2ZGBaXD+TLV9RiOJcO6uwGGuUGQNwnDFb5Xq3ffPiVa"
    b"emqyeMUz1srF8ylzmJi5ZnLNQYdXkBMOQB6tbrrrrl2lQrHT9Hv2hX4xp4WhUekNhRqGJihMupBU"
    b"hxa6IgxXVYxGY+Z5k8Q3LhI9R77t0rXKnLvlWZE0o0+HAByG0rsqYkHYPAfqyAiBYQbL4hXKOnUO"
    b"1PLLaCoadb9CwkmJAByFfmemxcIAPAtg/uheF5MQnoX27DEpMHaGYRiGYRiGYRiGYRiGYRiGYRiG"
    b"YZAF/j92xfvTvkvz8gAAAABJRU5ErkJggg=="
)


def build_executable():
    if sys.platform != "win32":
        raise SystemExit("Run the Windows build on Windows.")
    entry = Path(__file__).resolve()
    root = entry.parent
    output = root / "dist" / "windows"
    with tempfile.TemporaryDirectory(prefix="csv-explorer-icon-") as directory:
        icon = Path(directory) / "csv_explorer.ico"
        icon.write_bytes(base64.b64decode(_ICON))
        command = [
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed",
            "--name", "CSV Explorer", "--distpath", str(output),
            "--specpath", str(root / "build"), "--icon", str(icon),
        ]
        for package in ("pyarrow", "pandas", "numpy", "IPython", "matplotlib", "PyQt5", "PyQt6"):
            command.extend(("--exclude-module", package))
        subprocess.run([*command, str(entry)], cwd=root, check=True)
    print(output / "CSV Explorer.exe")


def main():
    if sys.argv[1:] == ["--build-exe"] and not getattr(sys, "frozen", False):
        build_executable()
        return 0

    app = QApplication(sys.argv)
    app.setApplicationName("CSV Explorer")
    app.setApplicationVersion(__version__)
    icon = QPixmap()
    icon.loadFromData(base64.b64decode(_ICON), "ICO")
    app.setWindowIcon(QIcon(icon))
    apply_dark_theme(app)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
