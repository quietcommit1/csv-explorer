"""CSV Explorer using Python's standard library."""

from __future__ import annotations

import base64
import codecs
import csv
import os
import queue
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tkinter as tk
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from io import StringIO, TextIOWrapper
from itertools import islice
from pathlib import Path
from time import monotonic
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.font import nametofont
from typing import Optional

__version__ = "0.1.0"
Progress = Callable[[str, int], None]
PREVIEW_BYTES = 16 * 1024 * 1024
PREVIEW_LIMIT = 1000


FALLBACK_ENCODING = "windows-1252"


SAMPLE_BYTES = 8192


DELIMITER_SAMPLE_BYTES = 256 * 1024


DEFAULT_DELIMITERS: tuple[str, ...] = (",", "|", "\t", ";", ":", "^", "~", "||")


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
    alternative: str | None = None


def _read_head(path: str, size: int = SAMPLE_BYTES) -> bytes:
    with open(path, "rb") as handle:
        return handle.read(size)


def _has_bom(path: str) -> bool:
    head = _read_head(path, 4)
    return any(head.startswith(bom) for bom in _BOMS.values())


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
    for encoding, bom in _BOMS.items():
        if head.startswith(bom):
            return EncodingResult(encoding=encoding, confidence=1.0, has_bom=True)

    try:
        codecs.getincrementaldecoder("utf-8")().decode(head, final=len(head) < SAMPLE_BYTES)
        return EncodingResult(encoding="utf-8", confidence=0.9, has_bom=False)
    except UnicodeDecodeError:
        return EncodingResult(encoding=FALLBACK_ENCODING, confidence=0.5, has_bom=False)


def _count_outside_quotes(line: str, delim: str, quote: str) -> int:
    if quote not in line:
        return line.count(delim)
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
    candidates = {}
    for delim in delimiters:
        counts = [_count_outside_quotes(line, delim, quote) for line in non_empty]
        if counts and counts[0]:
            count = counts[0]
            candidates[delim] = count, counts.count(count) / len(counts)

    alternative = None
    if "|" in candidates and "||" in candidates:
        pipes, pipe_confidence = candidates["|"]
        pairs, pair_confidence = candidates["||"]
        if pipes == 2 * pairs and pair_confidence >= 0.8:
            # The same pairs should not score twice for a single pipe.
            del candidates["|"]
            if pipe_confidence >= 0.8:
                alternative = "|"
    if not candidates:
        return DelimiterResult(delimiter=",", confidence=0.3, column_count=1)
    delim = max(candidates, key=lambda key: candidates[key][0] * candidates[key][1] ** 2)
    count, confidence = candidates[delim]
    return DelimiterResult(delim, confidence, count + 1, alternative if delim == "||" else None)


class IngestionError(Exception):
    """Raised when a file cannot be ingested or inspected."""


# ── CSV parsing and format-preserving edits ──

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


@dataclass
class TableRef:
    name: str
    source_path: str
    columns: list[ColumnInfo]
    source_version: tuple[int, ...]
    has_header: bool = True
    delimiter: str = ","
    encoding: str = "utf-8"
    quote: str = DEFAULT_QUOTE
    escape: str = DEFAULT_ESCAPE
    has_trailer: bool = False


_BOMS = {"utf-16-le": b"\xff\xfe", "utf-16-be": b"\xfe\xff", "utf-8-sig": b"\xef\xbb\xbf"}


_ENCODINGS = {"utf-8", "utf-8-sig", "utf-16-le", "utf-16-be", "windows-1252"}


_MAX_RECORD = 2_000_000


def supports_edit(ref: TableRef) -> bool:
    return (
        (len(ref.delimiter) == 1 or ref.delimiter == "||")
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
    raw: str, fields: list[str | None], changes: dict[int, str | None], ref: TableRef
) -> str:
    delim, quote = ref.delimiter, ref.quote
    field = _field_pattern(ref)
    start = 0
    copied_to = 0
    parts = []
    for index in range(len(ref.columns)):
        match = field.match(raw, start)
        if match is None:
            raise ValueError("Could not locate the original field.")
        end = match.end()
        if index < len(ref.columns) - 1 and not raw.startswith(delim, end):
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
                    or any(char in value for char in (delim[0], quote, "\r", "\n", "\ufeff"))
                ):
                    value = quote + value.replace(quote, quote * 2) + quote
                parts.extend((raw[copied_to:start], value))
                copied_to = end
        start = end + len(delim)
    if raw[end:] not in ("", "\r", "\n", "\r\n"):
        raise ValueError("The source record uses unsupported quoting.")
    return "".join((*parts, raw[copied_to:]))


def _is_trailer_candidate(ref, fields):
    if ref.has_trailer:
        return True
    first = fields[0]
    return (
        len(fields) != len(ref.columns) and first is not None
        and first.strip().casefold() in ("trailer", "footer")
    )


def _with_trailer_flag(ref, records):
    """Mark a candidate as metadata only after reaching the end of the file."""
    pending = None
    header = ref.has_header
    blanks = None

    def flush_blanks():
        if blanks is not None:
            with blanks:
                blanks.seek(0)
                for chunk in iter(lambda: blanks.read(65536), ""):
                    yield 0, [], chunk, False

    try:
        for number, fields, raw in records:
            if not fields and pending is not None:
                if raw:
                    if blanks is None:
                        blanks = tempfile.SpooledTemporaryFile(
                            max_size=65536, mode="w+t", encoding="utf-8", newline=""
                        )
                    blanks.write(raw)
                continue
            if pending is not None:
                yield (*pending, False)
                yield from flush_blanks()
                pending, blanks = None, None
            if fields and not header and _is_trailer_candidate(ref, fields):
                pending = number, fields, raw
            else:
                yield number, fields, raw, False
            if fields:
                header = False
        if pending is not None:
            yield (*pending, True)
            yield from flush_blanks()
    finally:
        if blanks is not None:
            blanks.close()


def _raw_records(handle, ref):
    raw = []
    for number, fields in enumerate(_reader(handle, raw, ref), 1):
        yield number, fields, "".join(raw)
        raw.clear()


@dataclass(frozen=True)
class SelectedRecord:
    number: int
    source_version: tuple[int, ...]
    values: tuple[str | None, ...]


def _matches_selected_row(selected, number, fields):
    if number != selected.number:
        return False
    if tuple(value or "" for value in fields) != tuple(value or "" for value in selected.values):
        raise ValueError("The selected row changed. Reopen the file.")
    return True


def stage_edit(
    ref: TableRef,
    key_column: int | None,
    key: str | None,
    changes: dict[int, str | None],
    progress: Progress,
    *,
    selected: SelectedRecord | None = None,
) -> Path | None:
    """Return a completed sibling file, or None if the matching field already has the value."""
    if not supports_edit(ref):
        raise ValueError("This encoding or delimiter is unsupported for in-place editing.")
    if selected is None and (key_column is None or not key):
        raise ValueError("Enter a nonempty key.")
    if selected is not None and selected.source_version != ref.source_version:
        raise ValueError("The selected row is out of date. Select the cell again.")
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
                with (
                    TextIOWrapper(binary, encoding=codec, newline="") as src,
                    closing(_with_trailer_flag(ref, _raw_records(src, ref))) as records,
                ):
                    operation = "selected row" if selected is not None else "key"
                    phase = f"Checking the {operation} and writing a temporary copy"
                    progress(phase, 0)
                    last_percent = 0
                    header = ref.has_header
                    data_row = 0
                    for number, fields, original, trailer in records:
                        updated = original
                        if fields and not trailer:
                            if len(fields) != len(ref.columns):
                                raise ValueError(
                                    f"Record {number:,} has {len(fields):,} fields. "
                                    f"Expected {len(ref.columns):,}."
                                )
                            if header:
                                header = False
                            else:
                                data_row += 1
                                matches = (
                                    _matches_selected_row(selected, data_row, fields)
                                    if selected is not None else fields[key_column] == key
                                )
                                if matches:
                                    if found:
                                        raise ValueError(
                                            "This key matches multiple records. Select a cell in "
                                            "the Data Viewer to update one row."
                                        )
                                    found = True
                                    updated = _replace_fields(original, fields, changes, ref)
                                    if updated != original:
                                        if len(updated.encode("utf-8")) > _MAX_RECORD:
                                            raise ValueError(
                                                "The updated record exceeds the CSV record limit."
                                            )
                                        changed = True
                        dst.write(updated)
                        if number and number % 8192 == 0:
                            percent = min(99, src.buffer.tell() * 100 // source_stat.st_size)
                            if percent > last_percent:
                                last_percent = percent
                                progress(phase, percent)
                    if not found:
                        if selected is not None:
                            raise ValueError("The selected row no longer exists. Reopen the file.")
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
_ICON_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAANG0lEQVR4nOVbe3BU1Rn/nXPP3fdm"
    "FxJDEoyKSEAYByo+qC9QR6W+/qiFETVaO7aOTmeqnem0Oo4h7Uz/aKc+WjtTtaUgPiqU8VGnKvhA"
    "aysUA1IBQR4BSUhIgIRNNrt7X6fznbsLAdnde6OBoN+wudzd7zvnfO/vvBh8QlOT5CsBPmsW0PFZ"
    "C8MIgNqG6XLlSmAW4DQ3QwJMfrU9SMlmNr0rcJLAzCYpaMxecFk5hDlLpLZ0LrML77c9I8/SBc6R"
    "DOMlEIODEwscYBwZSOywJTYsnsc2k8qONXa/AmBNUrJmxpzZTasqaidf2GiZuN1Ip6ZZth0wsmnY"
    "pgHGTqwXSAlwTSAYjkJo3A5Ekxs1gRcP9nT++aV7a7vIZZvnQ4Id2y1YkVYVNmNMNi7KNULTfjmQ"
    "Sp3RsW0tetq3IptO2Y5tSkm9jwRgDBoXLBCJa8macRQTEE+O7mJgv36mUTyucJqaOJqbnfICkHnf"
    "YQy3LbafdGzrh9s+Wo6u1g2WY9tc6DpjXGOu5kdEDFQWT8qQjiNty5RgcCrHThATLrwOwXDklY61"
    "y29d8btr0miSHM3sCCGwoxpic5aAL507XzYufvi5TLrv5vUrFlm5dB/XQ2HOwFRHeRcbkVBwSTOX"
    "kZoetM654hY9UVW3sqNj/fUX9U/NHO0ObDBxIWjctsh4OpvJ3NXy2pMG4AQ0PUDSxckEjHE4jgXL"
    "NMxpV9+pJ0aPeWPxHeLaOUskXzpXWYESAj+a+VsX5uY5kt+1fsVCUzEvTj7mCaR0wLkGoQf1T95Z"
    "bBqmOfvWRcbPiUcSwpEWIF2/n/PHrmggltyy9aMVtXu3rZN6OMpPRuaPtgTLyMjEmDOcKZfeZDDL"
    "bnjuR5H2piaw5mbmKEnMnA+N/CJYUXlHLjNQ19X6iS1CEU/Mk8uR3/n5HG9LEIEw6+lslf29+8Ii"
    "HPkJVYpUzaLgAu/Nh00BEFLeuWfrWuk4Ng21bOPEjG07sG3b88ey3Lrk+MpBgjPO2zevkqaZueX6"
    "J9sj7zUzi3gWqlBgzLntGTnOGOif2tP+GRNC5yS5cmAYJmKxKDTOPOcFYry/f0D9X9O4KmSGGyhz"
    "aULnB7s+d0zDqBsVrzsXwAeU8cSm+WBopsFgqu1IQUUO1zStNBMMuZyBmZeej+9cNQOm6U2lNJCA"
    "ztC6qxPPPP8qLMs6fi7BOaVGx8gOsGg8MZ0EMKqnhYtRT7WQG9hgaFDlrW1KLnSghAXQoB3HweSJ"
    "41F/ahTpAdV+eaCylQPx2JmIx6LYf6AXuq7lawv/oKg80ro1jINMfy9LVtVOpO+27JkuD83wmIOY"
    "YxqqQdJJqWapoUBAx9KXl6N156Q8A94sQNcZtu1oR+feLgR0HaZheGLgmExxBk1zWfAqRNvIEYux"
    "wrs4NDgGx3tkomgO7N3bheUr+xAKhz0Xh4QmhIbq2rovUVDSlJ/BzGWR6u0F1zQIQTNgDw2qtHV4"
    "Div8dk3mb1kmQuEoLrpyNk4b3wBdD/obvvRsuaVagW0Z6GjbhY8+eA+pnv3QA0FlnX5A+MJWac9W"
    "zF/z3Xmorq1ELguUKxdIM36DXXkaRlUexk9qQHXNWLy+7AWkevdDCN1XTOG+tW+amH7x5aiuq0S6"
    "zy6rSeJBD5CveuwkHyiJRgXWEu1T3wNpG/FkFDNmXTOkYMq9ozLYloV4Ion6cROQy1BuLU5OgxEC"
    "6NnXjX88vxgf/ft9JYRSg1RBMgjs2LIJLy9eoJ70XoqGMnY2I1Fzaj0qT6lRCvJjbdwrIrVJpXEo"
    "HIEeCOSnD6U7YhzIZbPYtX0zujv3lI2xxChpva+3B61bP1VPeveiWRJuOBpT6dkPcF/YPtJNAUgb"
    "gWAYuq57ptGEQDAYVs/hHNuQBDAUoMjsZ3BqdccnzVBBDIXIy8BcJo7Edb8rHQMG4wx+L0+HIYHw"
    "S+CatJeqj/AAXQ+41SXjio6qt2KxwLE1RVMoauhJNLalgWul+yIPoz6GVQAsnwb37Gori6sieoBh"
    "395utWydyw6gfWcbLKt4flcldpAj1XsAQtfVs621DUaOitRyGYfByGV81xvC15RS09CX6sWyZxd4"
    "pHHL3lg0jK7OPXhx4QIPmQAIBXXE4gls/HgtWlav9lShE100GspnKPnVC4DRRMKRiISDOP+ccZ5G"
    "pGkMB/uy2LBtDyoTUXx72plwbLeOPzaJhC4YdncexI62bpxZX436mgTMElZT6ItrDJt37EVv3wBt"
    "kHiOCcKP+ZuWhTGVFfjTw98ri0/pOB4G/rWuEzfd9xQu/tZ4LPjVTUhnAV6EF9sGRkeAR/+2Bg88"
    "+jLuv/1K3H/z+Tgw4Ob5on2R9kPA9x/6O95fsxV6lOYEcniCoJQSA9nyjTsOFTUMOYMqM/c9nXVp"
    "eRFt0vJaMMBhmu5CCT3TFtE4avWoaF/56Tj1cVzSIPfilIxq+iMXQYmOtF+MXtLvg2hY/t2lY19+"
    "TMeiwzccOL7hIPwSyLyvlgPyR9s+7JcUO9wldKlM/Vjg/l7waffpfle6PxevsG85jAKQNFHhDKMS"
    "3FsWEEA8H5F1oWF0hCMYLJUFOCp0IBzUleDoWaFzIMHLZwENqg+/MhBeEdVansbRmxrAE8+vKo8v"
    "gYAOfN6RQiQcwO7OHjz6wiqYVvEVdMV0iGHV+t1IVoSxan0rHoOFDGWOYlLL96ULoG1vLwJqlXmY"
    "KkFdaNjX04+Hn3itLD7LayYUFKitSmB7WzceeOw1pf1i4yPBkAskK0KoTMbw9uotWLZifX4hpXxf"
    "YyrjqoocnkqQUSFko2pUDPfcfJkvC1jyZgsmnFaN+xtnebYAYv7KCydixtR6zxbwyrsbsat9PwIB"
    "jyvE8FkKW7aDZEUEP75lhucY8P4nXVj48oeorxmF++fNQNouXQlSDHgMAstWfIwZU8fhvrnnIWV6"
    "qAQ1oGVTO7bu7EIwSAIYjtkg3PlAz0FvWcCMMvSlc4es58CAU7YSpICXyZlK4/RMmY7qr1wlmAu5"
    "ffith4Q/dFcIpQZzCI+5k6GC6ZIQiE7TiguAgHAKv/NDNKX7ZPmJ11D2GTmGGZTA+GGmPNGoU1/8"
    "uGyc8uFsXMUNRyLVn8FAzvRGwwDDtJDpz6jncMuAe0VUW9tCQ+e+FPb39kMIeahiOxbQwC1y6VgI"
    "V8yYhHMm1KnAWHKvR8UKqIA566Kz1dPNGiUygHIVoD9tq1rD3W0erkJIaIr5ZW99jAd/cAk6DlBI"
    "J1P9Ym6nIWcyEmeddgpe+E0jKL5lc7SwcbjU/aIAiBGJ2ZdMxo2XT4Zhuu/HolE72NLNTLWVGha+"
    "uhGtbfuQiIVh+9gbEJ4xVQZwEI+G8NeXPsS4ukrMnX02soabvoopiQZJzNPvlOO9gKKxqfKk/F5s"
    "9cjdQosENaxYvQuPLHobkVCgpFV+ZavCGmd46A+vYs2Gnbhu5hSMTsSOy1GXo82+Lz2Atz78DEve"
    "XKeU484FhigAqU5FeVvvp9QWDAgsWb4OL73zP4R9FB5fFZBF5QxbrTiRVXpmnvYQBoUiMeinLNfU"
    "4rqXNhQkY2F3mps/VXI8gdyclEAzRtK+V81rQifryRbexZaG6QXK7YFQFJwLpmTkAQrB5kQcmVaB"
    "Ny98P0SheJIIttHrxLoWxmetdI+LCBvrucacUCSmSVq1+JoBbbroeogHw1E6ILOWvusZNd3h7h0b"
    "yeq3YasejG5O1JwpbcuQQ9lmGqmgDnRahoxX1XFN6PstYA19v3QO6KgskzOboNG5WaEHnq1rOI+K"
    "6pP7gPAXgMGxbbtu4oUIBqPLnmtkKXWviDF5xFFZM73n6Ugs0VM5toGbRsb5OliBq/2cjFfWsmRV"
    "nW3lco/Q93TDDIdKYcYkHRt94e6x+8BZU8OMG8hUbMeh6eVIuRUyFKCFUsoYtjXp4ps0ronHn7sr"
    "tIWuBpDFo9iFicZF1qupnu4b1r35F5PO29O5e7/Hz040kOIoSxjZtDnlsrl6VX1Dy+7tn19SPeUM"
    "k3y/cGuEDyaiH+jwdGfXhnmJqpqV066+Q5fSMS0jq4LiyWAN7pF8roKeZebMyZfN0cecPmljet/u"
    "G95rHpdduvHIKzP8KGrZjPlY8bNp6Y51y69PnnLqPy+48V49UV3PjFzaIkG4hx3cTkbWx1WOZeak"
    "kU1bkYoqdt51d+s1p5/931TXp1e99NMzOprKX5pyQR2hzyPevth60HasX6T2d8fbN69GqmuXNI2s"
    "PdJukpAAhB7ilOrqJl6AZPVYQ+ihJ/7z7OsPbnvj2txgno6gQzE4fH1Ozvl9x7hodc09Vs6em8v0"
    "n25kB+jUNWzTXe87UdcHC9UglbehaBLBSBSBULRTBPVXMun+J5bcFd9AeMWY93119qrfdkTHnlpz"
    "rpSYzjnGSzph7t6iO2HBgXPVexYc2znHumz3wbXP35vsOTx2Sndf8jJ1U5Pk1BhOEqCxKn/3AMxX"
    "y1KyOUvBJ58CtpLe1Z8RALPUP2zqhhyc4rzA/wE5lKR6oTljwgAAAABJRU5ErkJggg=="
)


def _reader(handle, raw, ref):
    lines = _record_lines(handle, raw)
    if ref.delimiter == "||":
        return _double_pipe_records(lines, ref.quote)
    return csv.reader(lines, delimiter=ref.delimiter, quotechar=ref.quote, strict=True)


def _double_pipe_records(lines, quote):
    for line in lines:
        if line in ("\r", "\n", "\r\n"):
            yield []
            continue
        if quote not in line:
            fields = line.rstrip("\r\n").split("||")
            yield [value if value != "" else None for value in fields] if "" in fields else fields
            continue
        fields = []
        start = 0
        while True:
            if line.startswith(quote, start):
                parts = []
                pos = start + 1
                while True:
                    end = line.find(quote, pos)
                    if end < 0:
                        parts.append(line[pos:])
                        line = next(lines, None)
                        if line is None:
                            raise ValueError("Unterminated quoted field.")
                        pos = 0
                    elif line.startswith(quote, end + 1):
                        parts.append(line[pos:end + 1])
                        pos = end + 2
                    else:
                        parts.append(line[pos:end])
                        pos = end + 1
                        break
                fields.append("".join(parts))
            else:
                pos = line.find("||", start)
                if pos < 0:
                    pos = len(line.rstrip("\r\n"))
                fields.append(line[start:pos] if start != pos else None)
            if line.startswith("||", pos):
                start = pos + 2
            else:
                if line[pos:] not in ("", "\r", "\n", "\r\n"):
                    raise ValueError("Expected a double pipe or end of record after the field.")
                yield fields
                break


def _field_pattern(ref):
    q = re.escape(ref.quote)
    if ref.delimiter == "||":
        bare = r"(?:[^|\r\n]|\|(?!\|))*"
    else:
        bare = rf"[^{re.escape(ref.delimiter)}\r\n]*"
    return re.compile(rf'(?:{q}(?:{q}{q}|[^{q}])*{q}|(?!{q}){bare})')


def _records(ref, progress=None):
    """Yield logical records without promoting text to numbers or dates."""
    size = max(1, ref.source_version[2])
    codec = "utf-16" if ref.encoding.startswith("utf-16-") else ref.encoding
    last_percent = -1
    old_limit = csv.field_size_limit(_MAX_RECORD)
    try:
        with open(ref.source_path, "r", encoding=codec, newline="") as handle:
            raw = []
            field_pattern = _field_pattern(ref)
            reader = _reader(handle, raw, ref)
            for i, fields in enumerate(reader, 1):
                if fields:
                    if ref.delimiter != "||" and "" in fields:
                        record = "".join(raw)
                        pos = 0
                        for column, value in enumerate(fields):
                            match = field_pattern.match(record, pos)
                            if match is None:
                                raise ValueError(f"Could not read quoting in record {i:,}.")
                            end = match.end()
                            if end == pos and value == "":
                                fields[column] = None
                            pos = end + len(ref.delimiter)
                    yield i, fields
                raw.clear()
                if progress and i % 4096 == 0:
                    percent = min(99, handle.buffer.tell() * 100 // size)
                    if percent > last_percent:
                        last_percent = percent
                        progress(f"Reading {ref.name}", percent)
    finally:
        csv.field_size_limit(old_limit)


def _unchanged(ref):
    if fingerprint(os.stat(ref.source_path)) != ref.source_version:
        raise ValueError(f"{Path(ref.source_path).name} changed on disk. Open it again.")


def _rows(ref, progress=None, *, on_width_error=None):
    _unchanged(ref)
    expected = len(ref.columns)
    records = _records(ref, progress)
    tagged = _with_trailer_flag(ref, ((number, fields, "") for number, fields in records))
    try:
        if ref.has_header:
            next(tagged, None)
        for position, fields, _, trailer in tagged:
            if trailer:
                continue
            if len(fields) != expected:
                if on_width_error is None:
                    raise ValueError(
                        f"Record {position:,} has {len(fields):,} fields. Expected {expected:,}."
                    )
                on_width_error(position, expected, len(fields))
                continue
            yield tuple(fields)
    finally:
        tagged.close()
        records.close()
    _unchanged(ref)


@dataclass(frozen=True)
class MissingCheck:
    indices: tuple[int, ...]
    include_null: bool
    include_empty: bool
    include_whitespace: bool
    match_all: bool


@dataclass
class MissingScan:
    matches: int = 0
    skipped: int = 0
    first_skipped: tuple[int, int, int] | None = None

    def skip_record(self, position, expected, actual):
        self.skipped += 1
        if self.first_skipped is None:
            self.first_skipped = position, expected, actual

    def notice(self):
        if self.first_skipped is None:
            return ""
        position, expected, actual = self.first_skipped
        records = "record" if self.skipped == 1 else "records"
        return (
            f"Skipped {self.skipped:,} {records} with a different field count. "
            f"Record {position:,} was the first (expected {expected:,} fields, found {actual:,})."
        )


def _missing_rows(ref, check, scan, progress):
    def matches(value):
        return (
            (check.include_null and value is None)
            or (check.include_empty and value == "")
            or (check.include_whitespace and value is not None and value.isspace())
        )

    combine = all if check.match_all else any
    records = _rows(ref, progress, on_width_error=scan.skip_record)
    try:
        for record in records:
            selected = tuple(record[index] for index in check.indices)
            if combine(map(matches, selected)):
                scan.matches += 1
                yield selected
    finally:
        records.close()


def preview_missing(ref, check, progress):
    scan = MissingScan()
    records = _missing_rows(ref, check, scan, progress)
    try:
        rows, more = _bounded_rows(records, PREVIEW_LIMIT)
        if more:
            for _ in records:
                pass
    finally:
        records.close()
    return [ref.columns[i].name for i in check.indices], rows, more, scan


def _column_names(fields):
    names = set()
    columns = []
    for i, label in enumerate(fields):
        base = label or f"column{i}"
        name = base
        suffix = 1
        while name.lower() in names:
            name = f"{base}_{suffix}"
            suffix += 1
        names.add(name.lower())
        columns.append(ColumnInfo(name))
    return columns


def _statements(sql):
    # Split on complete SQLite statements, including strings containing semicolons.
    start = 0
    for match in re.finditer(";", sql):
        stop = match.end()
        if sqlite3.complete_statement(sql[start:stop]):
            yield sql[start:stop]
            start = stop
    if _IGNORED.match(sql, start).end() < len(sql):
        yield sql[start:]


class DelimiterChoice(Exception):
    def __init__(self, options):
        self.options = options


@dataclass(frozen=True)
class PreparedSource:
    rows: int
    index_column: str | None


def _preferred_index(columns):
    priorities = ("employeeid", "rollnumber", "rollno", "workerid", "id")
    candidates = {}
    for col in columns:
        normalized = re.sub(r"[^a-z0-9]", "", col.name.lower())
        is_id = re.search(r"(?:^|[^a-z0-9])(?:id|wid)$", col.name, re.I)
        if normalized in priorities or is_id or col.name.endswith(("Id", "ID")):
            candidates.setdefault(normalized, col.name)
    return next((candidates[key] for key in priorities if key in candidates),
                next(iter(candidates.values()), None))


def _source_order(ref):
    names = {column.name.lower() for column in ref.columns}
    return next((name for name in ("rowid", "_rowid_", "oid") if name not in names), None)


class SQLiteCatalog:
    def __init__(self):
        self._temp = tempfile.TemporaryDirectory(prefix="csv-explorer-")
        self._db = sqlite3.connect(
            Path(self._temp.name) / "session.sqlite", isolation_level=None, cached_statements=0
        )
        self._db.execute("PRAGMA temp_store = FILE")
        self._db.execute("PRAGMA cache_size = -65536")
        self._db.create_function(
            "regexp", 2, lambda pattern, value: None if value is None else (
                re.search(pattern, value) is not None
            ), deterministic=True
        )
        self.sources = {}
        self._loaded: dict[str, PreparedSource] = {}
        self._counter = 0

    def open(
        self, path, progress, *, delimiter=None, encoding=None, has_header=True,
        has_trailer=False, confirm_delimiter=False,
    ):
        path = os.path.realpath(path)
        version = fingerprint(os.stat(path))
        progress("Detecting CSV format", -1)
        encoding = detect_encoding(path, encoding).encoding
        codec = "utf-16" if encoding.startswith("utf-16-") else encoding
        if delimiter is None:
            detected = detect_delimiter(path, codec)
            delimiter = detected.delimiter
            if detected.alternative and confirm_delimiter:
                raise DelimiterChoice(
                    {
                        "delimiter": delimiter, "encoding": encoding, "has_header": has_header,
                        "has_trailer": has_trailer,
                    }
                )
        if delimiter not in DEFAULT_DELIMITERS:
            raise ValueError("Choose a supported separator in Open with options.")
        for ref in self.sources.values():
            if (os.path.normcase(ref.source_path), ref.source_version, ref.delimiter,
                ref.encoding, ref.has_header, ref.has_trailer) == (
                os.path.normcase(path), version, delimiter, encoding, has_header, has_trailer
            ):
                return ref
        while True:
            self._counter += 1
            name, alias = f"t{self._counter}", f"csv_tbl_{self._counter}"
            taken = self._db.execute(
                "SELECT name FROM sqlite_schema WHERE lower(name) IN (?, ?) UNION ALL "
                "SELECT name FROM sqlite_temp_schema WHERE lower(name) IN (?, ?)",
                (name, alias, name, alias),
            ).fetchone()
            if not taken:
                break
        ref = TableRef(
            name, path, [], version, has_header, delimiter, encoding, has_trailer=has_trailer
        )
        records = _records(ref)
        try:
            first = next(records, None)
        finally:
            records.close()
        if first is None:
            raise ValueError("The CSV is empty.")
        _, fields = first
        ref.columns = _column_names(fields if has_header else [None] * len(fields))
        _unchanged(ref)
        columns = ", ".join(f"{quote_identifier(c.name)} TEXT" for c in ref.columns)
        self._db.execute(f"CREATE TABLE {name} ({columns})")
        self._db.execute(f"CREATE VIEW {alias} AS SELECT * FROM {name}")
        self.sources[name] = ref
        return ref

    def close(self):
        self._db.close()
        self._temp.cleanup()

    def find_source(self, name):
        name = name.lower()
        if name.startswith("csv_tbl_"):
            name = "t" + name.removeprefix("csv_tbl_")
        return self.sources.get(name)

    def _page_rows(self, ref, offset, limit):
        order = _source_order(ref) if ref.name in self._loaded else None
        if order:
            _unchanged(ref)
            cursor = self._db.execute(
                f"SELECT * FROM {ref.name} ORDER BY {order} LIMIT ? OFFSET ?", (limit, offset)
            )
            try:
                yield from cursor
            finally:
                cursor.close()
        else:
            rows = _rows(ref)
            try:
                yield from islice(rows, offset, offset + limit)
            finally:
                rows.close()

    def page(self, ref, offset, limit):
        rows = self._page_rows(ref, offset, limit + 1)
        try:
            return _bounded_rows(rows, limit)
        finally:
            rows.close()

    def count(self, ref, progress):
        if prepared := self._loaded.get(ref.name):
            _unchanged(ref)
            return prepared.rows
        return sum(1 for _ in _rows(ref, progress))

    def preview_missing(self, ref, check, progress):
        order = _source_order(ref) if ref.name in self._loaded else None
        if not order:
            return preview_missing(ref, check, progress)
        _unchanged(ref)
        names = [ref.columns[index].name for index in check.indices]
        columns = list(map(quote_identifier, names))
        tests = [expression for use, expression in (
            (check.include_null, "{} IS NULL"),
            (check.include_empty, "{} = ''"),
            (check.include_whitespace, r"{} REGEXP '^\s+$'"),
        ) if use]
        if not tests:
            return names, [], False, MissingScan()
        join = " AND " if check.match_all else " OR "
        condition = join.join(
            "(" + " OR ".join(test.format(col) for test in tests) + ")" for col in columns
        )
        progress("Checking prepared SQLite data", -1)
        scan = MissingScan(matches=self._db.execute(
            f"SELECT COUNT(*) FROM {ref.name} WHERE {condition}"
        ).fetchone()[0])
        cursor = self._db.execute(
            f"SELECT {', '.join(columns)} FROM {ref.name} WHERE {condition} "
            f"ORDER BY {order} LIMIT ?", (PREVIEW_LIMIT + 1,)
        )
        try:
            rows, more = fetch_preview(cursor, PREVIEW_LIMIT)
            return names, rows, more, scan
        finally:
            cursor.close()

    def prepare(self, ref, progress):
        self._load(ref, progress)
        return self._loaded[ref.name]

    def update(self, ref, key_column, key, changes, progress, *, selected=None):
        stage = stage_edit(ref, key_column, key, changes, progress, selected=selected)
        if stage is None:
            return False
        try:
            _unchanged(ref)
            progress("Replacing the source file", -1)
            os.replace(stage, ref.source_path)
            ref.source_version = fingerprint(os.stat(ref.source_path))
            self._loaded.pop(ref.name, None)
        finally:
            stage.unlink(missing_ok=True)
        return True

    def _load(self, ref, progress):
        _unchanged(ref)
        if ref.name in self._loaded:
            return
        columns = ", ".join("?" for _ in ref.columns)
        index_column = _preferred_index(ref.columns)
        index_name = f"_csv_index_{ref.name}"
        progress(f"Preparing {ref.name} for SQL", 0)
        self._db.execute("BEGIN")
        try:
            self._db.execute(f"DROP INDEX IF EXISTS {index_name}")
            self._db.execute(f"DELETE FROM {ref.name}")
            with closing(self._db.executemany(
                f"INSERT INTO {ref.name} VALUES ({columns})", _rows(ref, progress)
            )) as cursor:
                count = cursor.rowcount
            if index_column is not None:
                progress(f"Indexing {ref.name}.{index_column}", -1)
                self._db.execute(
                    f"CREATE INDEX {index_name} ON {ref.name} ({quote_identifier(index_column)})"
                )
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        self._loaded[ref.name] = PreparedSource(count, index_column)

    def _authorize(self, needed, readonly=False):
        writes = {
            sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
            sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_DROP_TEMP_TABLE,
            sqlite3.SQLITE_DROP_VIEW, sqlite3.SQLITE_DROP_TEMP_VIEW,
            sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_TEMP_TABLE,
            sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_CREATE_TEMP_VIEW,
        }

        def authorize(action, first, second, schema, origin):
            if action == sqlite3.SQLITE_READ:
                ref = self.find_source(first or "")
                if ref:
                    needed.add(ref.name)
            protected = (action in writes and self.find_source(first or "")) or (
                action == sqlite3.SQLITE_ALTER_TABLE and self.find_source(second or "")
            )
            reserved_index = (
                action in (sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX)
                and (first or "").lower().startswith("_csv_index_")
            )
            if protected or reserved_index or action in (
                sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
                sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT,
            ):
                return sqlite3.SQLITE_DENY
            if readonly and action not in (
                sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION,
                sqlite3.SQLITE_RECURSIVE,
            ):
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_PRAGMA and first not in (
                "table_info", "table_xinfo", "table_list", "index_list",
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        return authorize

    def _sql(self, sql, params, progress, readonly=False):
        needed = set()
        self._db.set_authorizer(self._authorize(needed, readonly))
        try:
            start = _IGNORED.match(sql).end()
            plan = sql if re.match(r"EXPLAIN\b", sql[start:], re.I) else "EXPLAIN " + sql
            self._db.execute(plan, params).close()
        finally:
            self._db.set_authorizer(None)
        for name in sorted(needed):
            self._load(self.sources[name], progress)
        progress("Executing SQLite statement", -1)
        self._db.set_authorizer(self._authorize(set(), readonly))
        try:
            return self._db.execute(sql, params)
        finally:
            self._db.set_authorizer(None)

    def query(self, sql, progress, params=()):
        statements = list(_statements(sql))
        if not statements:
            raise ValueError("Enter a SQL statement.")
        if len(statements) == 1 and not params:
            preview = re.fullmatch(
                r"\s*SELECT\s+\*\s+FROM\s+(t[0-9]+|csv_tbl_[0-9]+)"
                r"\s+LIMIT\s+([0-9]{1,18})\s*;?\s*", statements[0], re.I,
            )
            if preview and (ref := self.find_source(preview[1])):
                limit = min(int(preview[2]), PREVIEW_LIMIT + 1)
                progress(f"Reading {ref.name} preview", -1)
                rows = self._page_rows(ref, 0, limit)
                try:
                    data, more = _bounded_rows(rows, PREVIEW_LIMIT)
                finally:
                    rows.close()
                return [col.name for col in ref.columns], data, more
        for statement in statements[:-1]:
            self._sql(statement, (), progress).close()
        with_cursor = self._sql(statements[-1], params, progress)
        try:
            columns = [item[0] for item in with_cursor.description or ()]
            rows, more = fetch_preview(with_cursor, PREVIEW_LIMIT)
            return columns, rows, more
        finally:
            with_cursor.close()

    def _export_path(self, destination):
        path = Path(destination)
        source_paths = {os.path.normcase(ref.source_path) for ref in self.sources.values()}
        if os.path.normcase(os.path.realpath(path)) in source_paths or (
            path.exists() and any(
                os.path.samefile(path, ref.source_path)
                for ref in self.sources.values() if os.path.exists(ref.source_path)
            )
        ):
            raise ValueError("Choose a destination outside the opened source CSVs.")
        return path

    def export(self, sql, params, destination, progress):
        statements = list(_statements(sql))
        if len(statements) != 1:
            raise ValueError("Choose one SELECT statement to export.")
        path = self._export_path(destination)
        cursor = self._sql(statements[0], params, progress, readonly=True)
        try:
            if cursor.description is None:
                raise ValueError("Choose a query that returns rows.")
            progress("Exporting CSV", -1)
            return self._write_export(path, [item[0] for item in cursor.description], cursor)
        finally:
            cursor.close()

    def export_missing(self, ref, check, destination, progress):
        path = self._export_path(destination)
        scan = MissingScan()
        records = _missing_rows(ref, check, scan, progress)
        try:
            self._write_export(path, [ref.columns[i].name for i in check.indices], records)
        finally:
            records.close()
        return scan

    def _write_export(self, path, columns, rows):
        stage = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=path.parent, delete=False, encoding="utf-8", newline=""
            ) as handle:
                stage = Path(handle.name)
                _write_csv_row(handle, columns)
                count = 0
                for row in rows:
                    _write_csv_row(handle, row)
                    count += 1
            os.replace(stage, self._export_path(path))
            return count
        finally:
            if stage:
                stage.unlink(missing_ok=True)


def _write_csv_row(handle, row):
    parts = []
    for value in row:
        if value is None:
            parts.append("")
            continue
        text = str(value)
        if not text or any(char in text for char in (",", '"', "\r", "\n")):
            text = '"' + text.replace('"', '""') + '"'
        parts.append(text)
    handle.write(",".join(parts) + "\r\n")


def _bounded_rows(records, limit):
    rows = []
    used = 0
    for row in records:
        used += sys.getsizeof(row) + sum(sys.getsizeof(value) for value in row)
        if len(rows) == limit or (rows and used > PREVIEW_BYTES):
            return rows, True
        rows.append(row)
    return rows, False


def apply_workspace_theme(root):
    style = ttk.Style(root)
    style.theme_use("clam")
    canvas, panel, ink, muted = "#f1f5fa", "#ffffff", "#172940", "#536780"
    line, blue, navy = "#d7e1ed", "#205fc4", "#16283f"
    family = "Segoe UI" if sys.platform == "win32" else nametofont("TkDefaultFont").cget("family")
    regular = (family, 10)
    bold = (family, 10, "bold")
    root.configure(background=canvas)
    style.configure(".", font=regular, foreground=ink, background=panel, bordercolor=line)
    style.configure("TFrame", background=panel)
    style.configure("TLabel", background=panel, foreground=ink)
    style.configure("Muted.TLabel", background=panel, foreground=muted)
    style.configure("Section.TLabel", font=bold, foreground=ink)
    style.configure("Page.TFrame", background=canvas)
    style.configure("Header.TFrame", background=navy)
    style.configure(
        "Title.TLabel", background=navy, foreground="#f9fbff", font=(family, 15, "bold")
    )
    style.configure("Footer.TFrame", background=canvas)
    style.configure("Footer.TLabel", background=canvas, foreground=muted)
    style.configure("TButton", padding=(11, 6), background=panel, foreground=ink, relief="solid")
    style.map("TButton", background=[("disabled", "#f1f4f8"), ("active", "#e8f0fa")],
              foreground=[("disabled", "#76859a")], bordercolor=[("focus", blue)])
    style.configure("Primary.TButton", background=blue, foreground="#ffffff", font=bold)
    style.map("Primary.TButton",
              background=[("disabled", "#e3eaf4"), ("pressed", "#174d9e"), ("active", "#2b70dd")],
              foreground=[("disabled", muted)], bordercolor=[("focus", "#8cb8ff")])
    style.configure("Header.TButton", background="#243b57", foreground="#f2f6fd",
                    bordercolor="#3c5676")
    style.map("Header.TButton", background=[("active", "#355375")],
              bordercolor=[("focus", "#8cb8ff")])
    style.configure("TNotebook", background=canvas, borderwidth=0, tabmargins=(0, 0, 0, 0))
    style.configure("TNotebook.Tab", background="#e7eef7", foreground=muted, padding=(12, 8))
    style.map("TNotebook.Tab", background=[("selected", panel), ("active", "#edf3fb")],
              foreground=[("selected", "#174b94")])
    style.configure("Treeview", background=panel, fieldbackground=panel, foreground=ink,
                    bordercolor=line, borderwidth=1, rowheight=28)
    style.configure("Treeview.Heading", background="#eaf0f8", foreground=ink, font=bold,
                    padding=(9, 7), bordercolor=line, relief="flat")
    style.map("Treeview", background=[("selected", "#dceaff")],
              foreground=[("selected", "#173e75")])
    style.map("Treeview.Heading", background=[("active", "#dee9f7")])
    style.configure("Sources.Treeview", borderwidth=0, rowheight=32)
    style.configure("TCombobox", padding=(5, 4), fieldbackground=panel, arrowsize=13)
    style.configure("Vertical.TScrollbar", arrowsize=11, background="#d4dfed", troughcolor=panel)
    style.configure("Horizontal.TScrollbar", arrowsize=11, background="#d4dfed", troughcolor=panel)
    style.configure("Horizontal.TProgressbar", background=blue, troughcolor="#dce5f0",
                    bordercolor=canvas, thickness=6)
    root.option_add("*Listbox.background", panel)
    root.option_add("*Listbox.foreground", ink)
    root.option_add("*Listbox.selectBackground", "#dceaff")
    root.option_add("*Listbox.selectForeground", "#173e75")
    root.option_add("*Listbox.font", regular)


class ResultGrid(ttk.Frame):
    SHIFT_MASK = 0x1
    CONTROL_MASK = 0x4

    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.columns = []
        self.cell = None
        self.menu_cell = None
        self.anchor_row = None
        self._redraw = None
        self.tree = ttk.Treeview(self, show="headings", selectmode="extended")
        self.tree.tag_configure("alternate", background="#f4f7fc")
        self.cell_outline = tk.Label(
            self.tree, anchor="w", padx=3, pady=0, borderwidth=0, highlightthickness=2,
            highlightbackground="#2661bc", background="#e9f2ff", foreground="#173e75",
            font=ttk.Style(self.tree).lookup("Treeview", "font", default="TkDefaultFont"),
        )
        ybar = ttk.Scrollbar(self, command=self.tree.yview)
        xbar = ttk.Scrollbar(self, orient="horizontal", command=self.tree.xview)

        def scrollbar_changed(bar, first, last):
            bar.set(first, last)
            self._schedule_outline()

        self.tree.configure(
            yscrollcommand=lambda first, last: scrollbar_changed(ybar, first, last),
            xscrollcommand=lambda first, last: scrollbar_changed(xbar, first, last),
        )
        self.tree.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        self.menu = tk.Menu(self.tree, tearoff=False)
        self.menu.add_command(label="Copy cell", command=self._copy_menu_cell)
        self.menu.add_command(label="Copy selected rows", command=self._copy_rows)
        self.menu.add_command(
            label="Copy rows with headers", command=lambda: self._copy_rows(headers=True)
        )
        for widget in (self.tree, self.cell_outline):
            widget.bind("<Button-1>", self._click_cell)
            widget.bind("<Button-3>", self._context_menu)
        for event in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.cell_outline.bind(
                event, lambda e, sequence=event: self._forward_scroll(e, sequence)
            )
        for event in ("<Configure>", "<B1-Motion>", "<ButtonRelease-1>"):
            self.tree.bind(event, lambda _: self._schedule_outline(), add="+")
        for key, movement in (("Left", (0, -1)), ("Right", (0, 1)),
                              ("Up", (-1, 0)), ("Down", (1, 0))):
            self.tree.bind(f"<{key}>", lambda _, move=movement: self._move_cell(*move))
        self.tree.bind("<Shift-F10>", self._keyboard_menu)
        self.tree.bind("<Control-a>", self._select_all)
        self.tree.bind("<Control-c>", self._copy_active)
        self.tree.bind("<<Copy>>", self._copy_active)
        if sys.platform == "darwin":
            self.tree.bind("<Command-c>", self._copy_active)
        self.bind("<Destroy>", self._destroy_grid, add="+")

    @staticmethod
    def _display_value(value):
        return "NULL" if value is None else str(value)[:512]

    def _pointer_cell(self, event):
        x = event.x_root - self.tree.winfo_rootx()
        y = event.y_root - self.tree.winfo_rooty()
        if self.tree.identify_region(x, y) != "cell":
            return None
        row = self.tree.identify_row(y)
        column = self.tree.identify_column(x)
        return (row, int(column[1:]) - 1) if row and column else None

    def _click_cell(self, event):
        cell = self._pointer_cell(event)
        if cell is None:
            return None
        row, column = cell
        if event.state & self.SHIFT_MASK:
            self.anchor_row = self.anchor_row or row
            anchor = int(self.anchor_row)
            first, last = sorted((anchor, int(row)))
            self._set_row_selection([str(index) for index in range(first, last + 1)], row)
        elif event.state & self.CONTROL_MASK:
            selected = set(self.tree.selection())
            if self.cell:
                selected.add(self.cell[0])
            if row in selected:
                selected.remove(row)
            else:
                selected.add(row)
            self._set_row_selection(list(selected), row)
            self.anchor_row = row
        else:
            self._select_cell(row, column)
        self.tree.focus_set()
        return "break"

    def _set_row_selection(self, selected, focus):
        self.cell = None
        self.menu_cell = None
        self.cell_outline.place_forget()
        self.tree.selection_set(selected)
        if focus:
            self.tree.focus(focus)

    def _select_cell(self, row, column):
        self.tree.selection_set(())
        self.tree.focus(row)
        self.anchor_row = row
        self.cell = row, column
        self.menu_cell = None
        self._schedule_outline()

    def _schedule_outline(self):
        if self._redraw is None and self.winfo_exists():
            self._redraw = self.after_idle(self._draw_outline)

    def _draw_outline(self):
        self._redraw = None
        if self.cell is None:
            self.cell_outline.place_forget()
            return
        row, column = self.cell
        box = self.tree.bbox(row, f"c{column}")
        if not box or box[0] >= self.tree.winfo_width() or box[0] + box[2] <= 0:
            self.cell_outline.place_forget()
            return
        self.cell_outline.configure(text=self._display_value(self.rows[int(row)][column]))
        self.cell_outline.place(x=box[0], y=box[1], width=box[2], height=box[3])
        self.cell_outline.lift()

    def _destroy_grid(self, event):
        if event.widget is self and self._redraw is not None:
            self.after_cancel(self._redraw)
            self._redraw = None

    def _forward_scroll(self, event, sequence):
        options = {"delta": event.delta} if sequence == "<MouseWheel>" else {}
        self.tree.event_generate(sequence, **options)
        return "break"

    def _move_cell(self, row_delta, column_delta):
        if self.cell is None:
            return None
        row, column = self.cell
        next_row = str(max(0, min(len(self.rows) - 1, int(row) + row_delta)))
        next_column = max(0, min(len(self.columns) - 1, column + column_delta))
        self._select_cell(next_row, next_column)
        self.tree.see(next_row)
        if next_column != column:
            self._scroll_to_column(next_column)
        return "break"

    def _scroll_to_column(self, column):
        widths = [self.tree.column(f"c{i}", "width") for i in range(len(self.columns))]
        total = sum(widths)
        first, last = self.tree.xview()
        left, right = first * total, last * total
        start = sum(widths[:column])
        end = start + widths[column]
        if start < left:
            self.tree.xview_moveto(start / total)
        elif end > right:
            self.tree.xview_moveto(min(start, end - (right - left)) / total)

    def _context_menu(self, event):
        cell = self._pointer_cell(event)
        if cell:
            row, column = cell
            if row not in self.tree.selection():
                self._select_cell(row, column)
            self.menu_cell = cell
            self.tree.focus_set()
        else:
            self.menu_cell = self.cell
        return self._show_menu(event.x_root, event.y_root)

    def _keyboard_menu(self, _event):
        self.menu_cell = self.cell
        return self._show_menu(self.tree.winfo_rootx() + 20, self.tree.winfo_rooty() + 20)

    def _selected_rows(self):
        selected = sorted(map(int, self.tree.selection()))
        if not selected and self.cell is not None:
            selected = [int(self.cell[0])]
        return selected

    def _show_menu(self, x, y):
        if not self._selected_rows():
            return "break"
        self.menu.entryconfigure(0, state="normal" if self.menu_cell else "disabled")
        try:
            self.menu.tk_popup(x, y)
        finally:
            self.menu.grab_release()
        return "break"

    def _select_all(self, _event):
        self._set_row_selection(self.tree.get_children(), self.tree.focus())
        return "break"

    def _copy_active(self, _event):
        if self.cell:
            self._copy_cell(self.cell)
        else:
            self._copy_rows()
        return "break"

    def _copy_menu_cell(self):
        if cell := self.menu_cell or self.cell:
            self._copy_cell(cell)

    def _copy_cell(self, cell):
        row, column = cell
        value = self.rows[int(row)][column]
        self._copy_text("" if value is None else str(value))

    def _copy_rows(self, *, headers=False):
        selected = self._selected_rows()
        if not selected:
            return
        buffer = StringIO(newline="")
        writer = csv.writer(buffer, dialect="excel-tab")
        if headers:
            writer.writerow(self.columns)
        writer.writerows(self.rows[index] for index in selected)
        self._copy_text(buffer.getvalue().removesuffix(writer.dialect.lineterminator))

    def _copy_text(self, text):
        self.clipboard_clear()
        self.clipboard_append(text)

    def set_rows(self, columns, rows):
        self._set_row_selection((), None)
        self.anchor_row = None
        self.columns = columns
        self.rows = rows
        self.tree.delete(*self.tree.get_children())
        ids = [f"c{i}" for i in range(len(columns))]
        self.tree.configure(columns=ids)
        for col, name in zip(ids, columns, strict=True):
            self.tree.heading(col, text=name)
            self.tree.column(col, width=155, minwidth=55, stretch=False)
        for i, row in enumerate(rows):
            self.tree.insert("", "end", iid=str(i), tags=("alternate",) if i % 2 else (), values=[
                self._display_value(value) for value in row
            ])


class SqlInput(ttk.Frame):
    _keywords = (
        "SELECT", "FROM", "WHERE", "JOIN", "LEFT JOIN", "GROUP BY", "ORDER BY",
        "LIMIT", "WITH", "UNION ALL", "COUNT", "UPDATE", "SET", "NULL",
    )

    def __init__(self, parent, sources, default):
        super().__init__(parent)
        self.sources = sources
        self.default = default
        self.gutter = tk.Text(
            self, width=5, padx=4, pady=8, takefocus=False, borderwidth=0, wrap="none",
            background="#1c2c43", foreground="#a3b7d2", font="TkFixedFont", state="disabled",
        )
        self.gutter.grid(row=0, column=0, sticky="ns")
        self.text = tk.Text(
            self, undo=True, wrap="none", height=10, padx=11, pady=8,
            font="TkFixedFont", borderwidth=0,
            background="#111f31", foreground="#e5edf8", insertbackground="white",
            selectbackground="#3b6496",
        )
        self.text.grid(row=0, column=1, sticky="nsew")
        vertical = ttk.Scrollbar(self, command=self.text.yview)
        horizontal = ttk.Scrollbar(self, orient="horizontal", command=self.text.xview)
        vertical.grid(row=0, column=2, sticky="ns")
        horizontal.grid(row=1, column=1, sticky="ew")
        self.text.configure(xscrollcommand=horizontal.set)

        def scroll(first, last):
            vertical.set(first, last)
            self.gutter.yview_moveto(first)

        self.text.configure(yscrollcommand=scroll)
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        self.text.tag_configure("keyword", foreground="#8ec3ff")
        self.text.tag_configure("literal", foreground="#a7d8ac")
        self.text.tag_configure("comment", foreground="#91a3b9")
        self.text.bind("<<Modified>>", self._refresh)
        self.text.bind("<KeyRelease>", self._typed)
        self.text.bind("<Control-space>", self._force_suggest)
        self.text.bind("<Return>", self._accept)
        self.text.bind("<Tab>", self._accept)
        self.text.bind("<Escape>", lambda event: self._hide())
        self.text.bind("<Down>", lambda event: self._move_choice(1))
        self.text.bind("<Up>", lambda event: self._move_choice(-1))
        self.text.bind(
            "<FocusOut>", lambda _: self.winfo_toplevel().after_idle(self._hide_on_blur)
        )
        self.popup = None
        self._prefix = 0
        self._choices = {}
        if default:
            self.text.insert("1.0", f"SELECT *\nFROM {default.name}\nLIMIT 100;")
            self.text.mark_set("insert", "1.0")

    def statement(self):
        if self.text.tag_ranges("sel"):
            return self.text.get("sel.first", "sel.last").strip()
        return self.text.get("1.0", "end-1c").strip()

    def _refresh(self, _event=None):
        if not self.text.edit_modified():
            return
        self.text.edit_modified(False)
        source = self.text.get("1.0", "end-1c")
        lines = source.count("\n") + 1
        self.gutter.configure(state="normal")
        self.gutter.delete("1.0", "end")
        self.gutter.insert("1.0", "\n".join(f"{i:>4}" for i in range(1, lines + 1)))
        self.gutter.configure(state="disabled")
        self.gutter.yview_moveto(self.text.yview()[0])
        for tag in ("keyword", "literal", "comment"):
            self.text.tag_remove(tag, "1.0", "end")
        for match in re.finditer(
            r"(?P<comment>--[^\n]*|/\*[\s\S]*?\*/)|(?P<literal>'(?:[^']|'')*')|"
            r"(?P<keyword>\b(?:SELECT|FROM|WHERE|JOIN|AS|ORDER|BY|GROUP|LIMIT|"
            r"AND|OR|WITH|UNION|UPDATE|SET|NULL|COUNT|CREATE|TABLE|INSERT|DELETE)\b)",
            source, re.IGNORECASE,
        ):
            self.text.tag_add(match.lastgroup, f"1.0+{match.start()}c", f"1.0+{match.end()}c")

    def _hide(self):
        if self.popup is not None:
            self.popup.destroy()
            self.popup = None

    def _hide_on_blur(self):
        if not self.winfo_exists():
            return
        if self.focus_get() not in (self.text, getattr(self, "choices", None)):
            self._hide()

    def _force_suggest(self, _event):
        self._suggest(True)
        return "break"

    def _typed(self, event):
        if event.keysym not in ("Return", "Tab", "Escape") and (
            (event.char and event.char.isprintable()) or event.keysym == "BackSpace"
        ):
            self._suggest(False)

    def _suggest(self, force):
        line = self.text.get("insert linestart", "insert")
        prefix = re.search(r'(?:"[^"]*|[\w]+)$', line)
        word = prefix[0] if prefix else ""
        context = line[:len(line) - len(word)]
        table_only = bool(re.search(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+$", context, re.I))
        qualifier = re.search(r"\b(t\d+)\.$", context, re.I)
        if not (word or table_only or qualifier or force) or re.search(r"--|'[^']*$", line):
            self._hide()
            return
        choices = {name: name for name in self.sources}
        if not table_only:
            sql = self.text.get("1.0", "end-1c")
            names = re.findall(r'\b(?:FROM|JOIN|UPDATE)\s+"?(t\d+)"?', sql, re.I)
            if qualifier:
                names = [qualifier[1]]
                choices.clear()
            elif not names and self.default:
                names = [self.default.name]
            for name in names:
                table = self.sources.get(name.lower())
                if table:
                    choices.update({col.name: quote_identifier(col.name) for col in table.columns})
            if not qualifier:
                choices.update({word: word for word in self._keywords if word not in choices})
        matches = [key for key in choices if key.lower().startswith(word.lstrip('"').lower())]
        self._hide()
        box = self.text.bbox("insert")
        if not matches or box is None or (len(matches) == 1 and choices[matches[0]] == word):
            return
        self._choices = choices
        self._prefix = len(word)
        x, y, _, height = box
        popup = tk.Toplevel(self)
        popup.overrideredirect(True)
        popup.geometry(f"+{self.text.winfo_rootx() + x}+{self.text.winfo_rooty() + y + height}")
        self.popup = popup
        self.choices = tk.Listbox(popup, height=min(8, len(matches)), exportselection=False)
        self.choices.pack(fill="both", expand=True)
        for match in matches:
            self.choices.insert("end", match)
        self.choices.selection_set(0)
        self.choices.bind("<Button-1>", self._pick_choice)

    def _move_choice(self, delta):
        if self.popup is not None:
            current = self.choices.curselection()
            index = max(0, min(self.choices.size() - 1, (current[0] if current else 0) + delta))
            self.choices.selection_clear(0, "end")
            self.choices.selection_set(index)
            self.choices.see(index)
            return "break"

    def _pick_choice(self, event):
        self._insert_choice(self.choices.get(self.choices.nearest(event.y)))
        return "break"

    def _accept(self, _event):
        if self.popup is not None:
            current = self.choices.curselection()
            if current:
                self._insert_choice(self.choices.get(current[0]))
                return "break"

    def _insert_choice(self, name):
        self._hide()
        self.text.delete(f"insert-{self._prefix}c", "insert")
        self.text.insert("insert", self._choices[name])
        self.text.focus_set()


def _update_progress_bar(bar, percent):
    mode = "indeterminate" if percent < 0 else "determinate"
    if bar.cget("mode") != mode:
        bar.stop()
        bar.configure(mode=mode)
        if percent < 0:
            bar.start(14)
    if percent >= 0:
        bar.configure(value=percent)


class OperationProgress(ttk.Frame):
    """Progress and elapsed time displayed beside the operation that started it."""

    def __init__(self, parent, before):
        super().__init__(parent, padding=(0, 4, 0, 8))
        self.before = before
        self.action = ""
        self.title = tk.StringVar()
        self.phase = tk.StringVar()
        self.timer = tk.StringVar()
        self.bar = ttk.Progressbar(self, length=124)
        ttk.Label(self, textvariable=self.title, style="Section.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(self, textvariable=self.timer, style="Muted.TLabel").grid(
            row=0, column=1, sticky="e", padx=(8, 0)
        )
        self.phase_label = ttk.Label(self, textvariable=self.phase, style="Muted.TLabel")
        self.phase_label.grid(row=1, column=0, sticky="w")
        self.bar.grid(row=1, column=1, sticky="e", padx=(8, 0))
        self.columnconfigure(0, weight=1)

    def start(self, action):
        self.action = action
        self.title.set(action)
        self.phase.set("")
        self.timer.set("0.0 s elapsed")
        self.phase_label.grid()
        self.bar.grid()
        self.pack(fill="x", before=self.before)
        _update_progress_bar(self.bar, -1)

    def report(self, phase, percent):
        if not self.winfo_exists():
            return
        label = phase if phase != self.action else ""
        if percent >= 0:
            label = f"{label or self.action} ({percent}%)"
        self.phase.set(label)
        _update_progress_bar(self.bar, percent)

    def tick(self, elapsed):
        if self.winfo_exists():
            self.timer.set(f"{elapsed:.1f} s elapsed")

    def finish(self, elapsed, failed):
        if not self.winfo_exists():
            return
        self.bar.stop()
        self.bar.configure(mode="determinate", value=0)
        self.bar.grid_remove()
        self.phase_label.grid_remove()
        self.title.set("Operation failed" if failed else "Complete")
        self.phase.set("")
        self.timer.set(f"{elapsed:.1f} s elapsed")


class SqlTab(ttk.Frame):
    def __init__(self, app, source):
        super().__init__(app.tabs, padding=8)
        self.app = app
        self.source = source
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", pady=(0, 8))
        ttk.Button(toolbar, text="Run query", style="Primary.TButton", command=self.run).pack(
            side="left"
        )
        if source:
            ttk.Button(toolbar, text="Prepare SQL", command=self.prepare).pack(side="left", padx=8)
        ttk.Button(toolbar, text="Export query CSV", command=self.export).pack(side="left", padx=4)
        caption = f"{source.name}  |  {Path(source.source_path).name}" if source else "SQLite SQL"
        ttk.Label(toolbar, text=caption, style="Muted.TLabel").pack(side="left", padx=8)
        ttk.Label(toolbar, text="Ctrl+Enter", style="Muted.TLabel").pack(side="right")
        panels = ttk.Panedwindow(self, orient="vertical")
        panels.pack(fill="both", expand=True)
        self.activity = OperationProgress(self, before=panels)
        self.editor = SqlInput(panels, app.sources, source)
        results_panel = ttk.Frame(panels)
        results_header = ttk.Frame(results_panel, padding=(0, 8, 0, 6))
        results_header.pack(fill="x")
        ttk.Label(results_header, text="Query results", style="Section.TLabel").pack(side="left")
        self.status = tk.StringVar(value="Ready")
        ttk.Label(results_header, textvariable=self.status, style="Muted.TLabel").pack(side="right")
        self.results = ResultGrid(results_panel)
        self.results.pack(fill="both", expand=True)
        panels.add(self.editor, weight=1)
        panels.add(results_panel, weight=2)
        self.editor.text.bind("<Control-Return>", self._run_key)

    def prepare(self):
        def done(prepared):
            text = f"{prepared.rows:,} rows ready for SQL"
            if prepared.index_column is not None:
                text += f" | indexed {prepared.index_column}"
            self.status.set(text)

        self.app.submit(
            "Preparing data for SQL", lambda p: self.app.catalog.prepare(self.source, p),
            done, activity=self.activity,
        )

    def _run_key(self, _event):
        self.run()
        return "break"

    def run(self):
        sql = self.editor.statement()
        if not sql or self.app.busy:
            return
        match = target(sql)
        ref = self.app.catalog.find_source(match[0]) if match else None
        if ref is not None:
            try:
                key_column, key, values = parse_update(sql, match[1], ref.columns)
            except ValueError as error:
                messagebox.showerror("CSV update", str(error), parent=self)
                return
            if messagebox.askokcancel(
                "Save CSV update",
                f"Update {len(values)} field(s) in {Path(ref.source_path).name} "
                f"where {ref.columns[key_column].name} = {key!r}?",
                parent=self,
            ):
                self.app.save(ref, key_column, key, values, self.status, activity=self.activity)
            return

        def done(result):
            columns, rows, more = result
            self.results.set_rows(columns, rows)
            self.status.set(f"{'First ' if more else ''}{len(rows):,} rows displayed")

        self.app.submit(
            "Running query", lambda progress: self.app.catalog.query(sql, progress), done,
            activity=self.activity,
        )

    def export(self):
        sql = self.editor.statement()
        if sql:
            self.app.export(sql, (), self.status, activity=self.activity)


class DataTab(ttk.Frame):
    def __init__(self, app, ref):
        super().__init__(app.tabs, padding=8)
        self.app = app
        self.ref = ref
        self.offset = 0
        self.page_version = ref.source_version
        self.history = []
        self.more = False
        self.total = tk.StringVar(value="")
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", pady=(0, 8))
        title = ttk.Frame(self, padding=(0, 0, 0, 5))
        title.pack(fill="x", before=toolbar)
        ttk.Label(title, text=Path(ref.source_path).name, style="Section.TLabel").pack(side="left")
        caption = f"{ref.name}  |  {len(ref.columns)} columns  |  {ref.encoding.upper()}"
        if ref.has_trailer:
            caption += "  |  Trailer excluded"
        ttk.Label(toolbar, text=caption, style="Muted.TLabel").pack(side="left")
        for label, action in (
            ("Update field", lambda: FieldDialog(app, self)),
            ("NULL and duplicates", lambda: QualityDialog(app, ref)),
            ("Count rows", self.count),
        ):
            ttk.Button(toolbar, text=label, command=action).pack(side="right", padx=3)
        ttk.Label(toolbar, textvariable=self.total).pack(side="right")
        self.grid_view = ResultGrid(self)
        self.grid_view.pack(fill="both", expand=True)
        nav = ttk.Frame(self)
        nav.pack(fill="x", pady=(8, 0))
        self.size = tk.StringVar(value="1000")
        ttk.Label(nav, text="Rows per page").pack(side="left")
        pages = ttk.Combobox(nav, textvariable=self.size, values=(100, 1000, 10000),
                             state="readonly", width=7)
        pages.pack(side="left", padx=6)
        pages.bind("<<ComboboxSelected>>", lambda event: self.reset())
        self.next_btn = ttk.Button(nav, text="Next", command=self.next)
        self.next_btn.pack(side="right", padx=3)
        self.prev_btn = ttk.Button(nav, text="Previous", command=self.previous)
        self.prev_btn.pack(side="right", padx=3)
        self.info = tk.StringVar(value="")
        ttk.Label(nav, textvariable=self.info).pack(side="right", padx=6)

    def count(self):
        self.app.submit("Counting rows", lambda p: self.app.catalog.count(self.ref, p),
                        lambda n: self.total.set(f"{n:,} rows"))

    def reset(self):
        if not self.app.busy:
            self.load(0, [])

    def next(self):
        if self.more:
            self.load(self.offset + len(self.grid_view.rows), [*self.history, self.offset])

    def previous(self):
        if self.history:
            self.load(self.history[-1], self.history[:-1])

    def load(self, offset, history, *, selected_cell=None):
        size = int(self.size.get())

        def read(_):
            version = self.ref.source_version
            return self.app.catalog.page(self.ref, offset, size), version

        def done(result):
            (rows, self.more), self.page_version = result
            self.offset, self.history = offset, history
            self.grid_view.set_rows([c.name for c in self.ref.columns], rows)
            summary = f"Page {len(history) + 1:,}  |  {len(rows):,} displayed"
            if selected_cell is not None:
                row, column = selected_cell
                if 0 <= row < len(rows):
                    self.grid_view._select_cell(str(row), column)
                    self.grid_view.tree.see(str(row))
                    self.grid_view._scroll_to_column(column)
                    summary += f"  |  Saved data row {offset + row + 1:,}"
            self.info.set(summary)
            self.next_btn.state(["!disabled"] if self.more else ["disabled"])
            self.prev_btn.state(["!disabled"] if history else ["disabled"])

        self.app.submit("Reading CSV page", read, done)


def _key_order(ref):
    return sorted((col.name for col in ref.columns), key=lambda name: (
        not bool(re.search(r"(id|roll(?:number|no)?)$", re.sub(r"\W|_", "", name), re.I)), name
    ))


class FormatDialog(simpledialog.Dialog):
    _separators = (None, ",", "\t", ";", "|", "||", "^", ":", "~")
    _encodings = (None, "utf-8", "windows-1252")

    def __init__(self, parent, title, suggested=None):
        self.suggested = suggested or {}
        super().__init__(parent, title)

    def body(self, frame):
        ttk.Label(frame, text="Separator").grid(row=0, column=0, sticky="w")
        self.separator = ttk.Combobox(frame, state="readonly", values=(
            "Automatic", "Comma", "Tab", "Semicolon", "Single pipe (|)",
            "Double pipe (||)", "Caret", "Colon", "Tilde",
        ))
        self.separator.current(self._separators.index(self.suggested.get("delimiter")))
        self.separator.grid(row=0, column=1, padx=6, pady=4)
        ttk.Label(frame, text="Encoding").grid(row=1, column=0, sticky="w")
        self.encoding = ttk.Combobox(frame, state="readonly", values=(
            "Automatic", "UTF-8", "Windows-1252",
        ))
        codec = self.suggested.get("encoding")
        self.encoding.current(self._encodings.index(codec) if codec in self._encodings else 0)
        self.encoding.grid(row=1, column=1, padx=6, pady=4)
        self.header = tk.BooleanVar(value=self.suggested.get("has_header", True))
        ttk.Checkbutton(frame, text="First row contains column names", variable=self.header).grid(
            row=2, column=0, columnspan=2, sticky="w"
        )
        self.trailer = tk.BooleanVar(value=self.suggested.get("has_trailer", False))
        ttk.Checkbutton(frame, text="Last record is a trailer", variable=self.trailer).grid(
            row=3, column=0, columnspan=2, sticky="w"
        )
        if self.suggested:
            ttk.Label(
                frame,
                text="A single pipe treats || as two separators with an empty field between them.",
                wraplength=360,
            ).grid(row=4, column=0, columnspan=2, pady=(5, 0), sticky="w")
        return self.separator

    def apply(self):
        self.result = {
            "delimiter": self._separators[self.separator.current()],
            "encoding": self._encodings[self.encoding.current()],
            "has_header": self.header.get(),
            "has_trailer": self.trailer.get(),
        }


class FieldDialog(simpledialog.Dialog):
    def __init__(self, app, tab):
        if app.busy:
            return
        self.ref = tab.ref
        selected_rows = tab.grid_view._selected_rows()
        if len(selected_rows) > 1:
            messagebox.showinfo(
                "Update field", "Select one cell or one row to edit.", parent=app.root
            )
            return
        self.selected = None
        if selected_rows:
            row = selected_rows[0]
            self.selected = SelectedRecord(
                tab.offset + row + 1, tab.page_version, tuple(tab.grid_view.rows[row])
            )
        self.selected_column = tab.grid_view.cell[1] if tab.grid_view.cell else None
        super().__init__(app.root, "Update one field")
        if self.result is not None:
            key_column, key, column, value = self.result
            app.save(
                self.ref, key_column, key, {column: value}, app.status, selected=self.selected
            )

    def body(self, frame):
        names = [col.name for col in self.ref.columns]
        self.column = ttk.Combobox(frame, state="readonly", values=names)
        self.column.current(self.selected_column or 0)
        self.value = tk.Text(frame, height=4, width=38)
        controls = []
        focus = self.value
        if self.selected is None:
            self.key_column = ttk.Combobox(frame, state="readonly", values=_key_order(self.ref))
            self.key_column.current(0)
            self.key = ttk.Entry(frame)
            controls.extend((("Key column", self.key_column), ("Exact key", self.key)))
            focus = self.key
        else:
            preferred = _key_order(self.ref)[:2]
            identifiers = []
            for name in preferred:
                value = self.selected.values[names.index(name)]
                if value:
                    identifiers.append(f"{name} {' '.join(value.split())[:48]}")
            summary = " | ".join([f"Data row {self.selected.number:,}", *identifiers])
            ttk.Label(frame, text=summary, wraplength=440).grid(
                row=0, columnspan=2, sticky="w", padx=4, pady=4
            )
            self.column.bind("<<ComboboxSelected>>", self._current_value)
            self._current_value()
        controls.extend((("Field", self.column), ("New value", self.value)))
        for row, (label, control) in enumerate(controls, 1):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=4, pady=4)
            control.grid(row=row, column=1, sticky="ew", padx=4, pady=4)
        if self.selected is None:
            ttk.Label(frame, text="Saving requires exactly one matching record.").grid(
                row=len(controls) + 1, columnspan=2, pady=4
            )
        return focus

    def _current_value(self, _event=None):
        value = self.selected.values[self.column.current()]
        self.value.delete("1.0", "end")
        if value is not None:
            self.value.insert("1.0", value)
        self.value.edit_modified(False)

    def buttonbox(self):
        buttons = ttk.Frame(self)
        ttk.Button(buttons, text="Save to original", command=self.ok).pack(side="left", padx=4)
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="left", padx=4)
        buttons.pack(pady=5)

    def validate(self):
        if self.selected is not None or self.key.get():
            return True
        messagebox.showerror("Update field", "Enter an exact key value.", parent=self)
        return False

    def apply(self):
        column = self.column.current()
        value = self.value.get("1.0", "end-1c")
        if self.selected is not None:
            previous = self.selected.values[column]
            if previous == value or not self.value.edit_modified():
                return
            self.result = None, None, column, value
        else:
            names = [col.name for col in self.ref.columns]
            self.result = names.index(self.key_column.get()), self.key.get(), column, value


class QualityDialog:
    def __init__(self, app, ref):
        self.app = app
        self.ref = ref
        self.export_action = None
        self.running = False
        self.window = tk.Toplevel(app.root)
        self.window.title("NULL and duplicates")
        self.window.geometry("920x620")
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill="both", expand=True)
        toolbar = ttk.Frame(frame)
        toolbar.pack(fill="x")
        self.mode = tk.StringVar(value="missing")
        self.mode_buttons = []
        for label, value in (("Missing values", "missing"), ("Duplicate values", "duplicates")):
            button = ttk.Radiobutton(
                toolbar, text=label, value=value, variable=self.mode, command=self._change_mode
            )
            button.pack(side="left", padx=(0, 14))
            self.mode_buttons.append(button)

        heading = ttk.Frame(frame)
        heading.pack(fill="x", pady=(8, 0))
        self.column_label = ttk.Label(
            heading, text="Columns to check", style="Section.TLabel"
        )
        self.column_label.pack(side="left")
        self.select_all = ttk.Button(heading, text="Select all columns", command=self._select_all)
        self.select_all.pack(side="right")

        column_frame = ttk.Frame(frame)
        column_frame.pack(fill="x", pady=6)
        self.columns = tk.Listbox(
            column_frame, selectmode="extended", height=5, exportselection=False
        )
        scroll = ttk.Scrollbar(column_frame, command=self.columns.yview)
        scroll.pack(side="right", fill="y")
        self.columns.configure(yscrollcommand=scroll.set)
        self.columns.pack(side="left", fill="both", expand=True)
        for col in ref.columns:
            self.columns.insert("end", col.name)
        self.columns.bind("<<ListboxSelect>>", self._selection_changed)

        self.options = ttk.Frame(frame)
        self.options.pack(fill="x", pady=(0, 6))
        self.null = tk.BooleanVar(value=True)
        self.empty = tk.BooleanVar()
        self.whitespace = tk.BooleanVar()
        self.missing_controls = []
        for label, var in (("SQL NULL", self.null), ("Empty text", self.empty),
                           ("Whitespace", self.whitespace)):
            button = ttk.Checkbutton(
                self.options, text=label, variable=var, command=self._clear_results
            )
            button.pack(side="left")
            self.missing_controls.append(button)
        self.match = ttk.Combobox(
            self.options, state="disabled",
            values=("Any selected column", "All selected columns"), width=20,
        )
        self.match.current(0)
        self.match.pack(side="left", padx=6)
        self.match.bind("<<ComboboxSelected>>", self._selection_changed)

        self.actions = ttk.Frame(frame)
        self.actions.pack(fill="x")
        self.run_button = ttk.Button(
            self.actions, text="Find missing values", style="Primary.TButton", command=self.run
        )
        self.run_button.pack(side="left")
        self.export_button = ttk.Button(
            self.actions, text="Export all matches", command=self.export, state="disabled"
        )
        self.export_button.pack(side="left", padx=8)
        self.result = ResultGrid(frame)
        self.result.pack(fill="both", expand=True, pady=8)
        self.activity = OperationProgress(frame, before=self.result)
        self.status = tk.StringVar()
        ttk.Label(frame, textvariable=self.status).pack(anchor="w")
        self.notice = tk.StringVar()
        ttk.Label(frame, textvariable=self.notice, wraplength=740).pack(anchor="w")

    def _select_all(self):
        self.columns.selection_set(0, "end")
        self._selection_changed()

    def _selection_changed(self, _event=None):
        if self.running:
            return
        self._sync_match()
        self._clear_results()

    def _clear_results(self):
        self.export_action = None
        self.export_button.state(["disabled"])
        self.result.set_rows([], [])
        self.activity.pack_forget()
        self.status.set("")
        self.notice.set("")

    def _sync_match(self):
        enabled = not self.running and len(self.columns.curselection()) > 1
        self.match.configure(state="readonly" if enabled else "disabled")

    def _change_mode(self):
        duplicates = self.mode.get() == "duplicates"
        if duplicates and len(self.columns.curselection()) > 1:
            self.columns.selection_clear(0, "end")
        self.columns.configure(selectmode="browse" if duplicates else "extended")
        self.column_label.configure(text="Column to check" if duplicates else "Columns to check")
        self.run_button.configure(text="Find duplicates" if duplicates else "Find missing values")
        if duplicates:
            self.options.pack_forget()
            self.select_all.pack_forget()
        else:
            self.options.pack(fill="x", pady=(0, 6), before=self.actions)
            self.select_all.pack(side="right")
        self._selection_changed()

    def _set_running(self, running):
        if not self.window.winfo_exists():
            return
        self.running = running
        self.columns.configure(state="disabled" if running else "normal")
        controls = (*self.mode_buttons, *self.missing_controls, self.run_button, self.select_all)
        for control in controls:
            control.state(["disabled" if running else "!disabled"])
        self.export_button.state(["disabled" if running or not self.export_action else "!disabled"])
        self._sync_match()

    def run(self):
        if self.app.busy:
            self.status.set("An operation is already in progress.")
            return
        selection = self.columns.curselection()
        if not selection:
            self.status.set("Select a column to check.")
            return
        table = quote_identifier(self.ref.name)
        columns = [self.ref.columns[i].name for i in selection]
        names = [quote_identifier(name) for name in columns]
        if self.mode.get() == "duplicates":
            column = names[0]
            activity_label = f"Checking {columns[0]} for duplicates"
            sql = (
                f"SELECT * FROM {table} WHERE {column} IN "
                f"(SELECT {column} FROM {table} WHERE {column} IS NOT NULL "
                f"GROUP BY {column} HAVING COUNT(*) > 1)"
            )

            def work(progress):
                return (*self.app.catalog.query(sql, progress), None)

            def export(destination, progress):
                return self.app.catalog.export(sql, (), destination, progress)
        else:
            checks = (self.null.get(), self.empty.get(), self.whitespace.get())
            if not any(checks):
                self.status.set("Choose a missing value type to check.")
                return
            if len(columns) == 1:
                activity_label = f"Checking {columns[0]} for missing values"
            else:
                activity_label = f"Checking {len(columns)} columns for missing values"
            check = MissingCheck(selection, *checks, match_all=self.match.current() == 1)

            def work(progress):
                return self.app.catalog.preview_missing(self.ref, check, progress)

            def export(destination, progress):
                return self.app.catalog.export_missing(self.ref, check, destination, progress)

        def done(result):
            if not self.window.winfo_exists():
                return
            headings, rows, more, scan = result
            self.result.set_rows(headings, rows)
            self.export_action = export
            if scan is None:
                self.status.set(f"{'First ' if more else ''}{len(rows):,} matching records")
            else:
                suffix = f" (showing {len(rows):,})" if more else ""
                records = "record" if scan.matches == 1 else "records"
                self.status.set(f"{scan.matches:,} matching {records}{suffix}")
                self.notice.set(scan.notice())

        self._clear_results()
        self._set_running(True)
        self.app.submit(
            activity_label, work, done,
            activity=self.activity, finished=lambda: self._set_running(False),
        )

    def export(self):
        def done(result):
            if not self.window.winfo_exists():
                return
            count = result
            if isinstance(result, MissingScan):
                count = result.matches
                self.notice.set(result.notice())
            rows = "row" if count == 1 else "rows"
            self.status.set(f"Exported {count:,} {rows}")

        if self.export_action and self.app.export_to_file(
            self.export_action, done, parent=self.window, activity=self.activity,
            finished=lambda: self._set_running(False),
        ):
            self._set_running(True)


class App:
    def __init__(self, root):
        self.root = root
        self.root.title("CSV Explorer")
        self.root.geometry("1220x790")
        self.root.minsize(880, 520)
        apply_workspace_theme(root)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.icon = tk.PhotoImage(data=_ICON_PNG)
        self.root.iconphoto(True, self.icon)
        self.header_icon = self.icon.subsample(2)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.catalog = self.pool.submit(SQLiteCatalog).result()
        self.events = queue.SimpleQueue()
        self.sources = {}
        self.data_tabs = {}
        self.sql_tabs = {}
        self.busy = False
        self.status = tk.StringVar(value="Ready")
        self._ui()

    def _ui(self):
        menubar = tk.Menu(self.root)
        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(label="Open CSV...", command=self.open, accelerator="Ctrl+O")
        file_menu.add_command(label="Open with options...", command=lambda: self.open(True))
        file_menu.add_command(label="New SQL query", command=self.new_sql, accelerator="Ctrl+N")
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.close)
        menubar.add_cascade(label="File", menu=file_menu)
        self.root.configure(menu=menubar)
        self.root.bind("<Control-o>", lambda _: self.open())
        self.root.bind("<Control-n>", lambda _: self.new_sql())
        header = ttk.Frame(self.root, style="Header.TFrame", padding=(14, 11))
        header.pack(fill="x")
        ttk.Label(header, image=self.header_icon, style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="CSV Explorer", style="Title.TLabel").pack(side="left", padx=(9, 0))
        ttk.Button(header, text="Open CSV", style="Primary.TButton", command=self.open).pack(
            side="right"
        )
        ttk.Button(header, text="New SQL query", style="Header.TButton", command=self.new_sql).pack(
            side="right", padx=8
        )
        ttk.Button(header, text="Close tab", style="Header.TButton", command=self.close_tab).pack(
            side="right"
        )

        workspace = ttk.Frame(self.root, style="Page.TFrame", padding=(12, 12, 12, 0))
        workspace.pack(fill="both", expand=True)
        workspace.columnconfigure(1, weight=1)
        workspace.rowconfigure(0, weight=1)
        sidebar = ttk.Frame(workspace, padding=12)
        sidebar.grid(row=0, column=0, sticky="ns", padx=(0, 10))
        ttk.Label(sidebar, text="Open files", style="Section.TLabel").pack(anchor="w", pady=(0, 8))
        source_panel = ttk.Frame(sidebar)
        source_panel.pack(fill="both", expand=True)
        self.source_list = ttk.Treeview(
            source_panel, columns=("table", "filename"), show="headings", selectmode="browse",
            style="Sources.Treeview",
        )
        self.source_list.heading("table", text="SQL")
        self.source_list.heading("filename", text="File")
        self.source_list.column("table", width=45, minwidth=45, stretch=False)
        self.source_list.column("filename", width=155, minwidth=90)
        self.source_list.grid(row=0, column=0, sticky="nsew")
        horizontal = ttk.Scrollbar(
            source_panel, orient="horizontal", command=self.source_list.xview
        )
        vertical = ttk.Scrollbar(source_panel, command=self.source_list.yview)
        horizontal.grid(row=1, column=0, sticky="ew")
        vertical.grid(row=0, column=1, sticky="ns")
        self.source_list.configure(xscrollcommand=horizontal.set, yscrollcommand=vertical.set)
        source_panel.columnconfigure(0, weight=1)
        source_panel.rowconfigure(0, weight=1)
        self.source_list.bind("<ButtonRelease-1>", self._browse_source)
        self.source_list.bind("<Return>", self._browse_source)
        self.file_count = tk.StringVar(value="No files open")
        ttk.Label(sidebar, textvariable=self.file_count, style="Muted.TLabel").pack(
            anchor="w", pady=(8, 0)
        )

        self.tabs = ttk.Notebook(workspace)
        self.tabs.grid(row=0, column=1, sticky="nsew")
        self.tabs.bind("<<NotebookTabChanged>>", self._dismiss_suggestions)
        footer = ttk.Frame(self.root, style="Footer.TFrame", padding=(14, 7))
        footer.pack(side="bottom", before=workspace, fill="x")
        ttk.Label(footer, textvariable=self.status, style="Footer.TLabel").pack(side="left")
        ttk.Label(footer, text="SQLite  /  Local files", style="Footer.TLabel").pack(side="right")
        self.progress = ttk.Progressbar(footer, length=150)
        self.new_sql()

    def _browse_source(self, _event=None):
        selection = self.source_list.selection()
        if self.busy or not selection:
            return
        ref = self.sources[selection[0]]
        tab = self._data_tab(ref)
        self.tabs.select(tab)

    def _dismiss_suggestions(self, _event):
        selected = self.tabs.select()
        for tab in self.tabs.winfo_children():
            if isinstance(tab, SqlTab) and str(tab) != selected:
                tab.editor._hide()

    def submit(self, label, work, done, *, activity=None, finished=None):
        if self.busy:
            return
        self.busy = True
        started = monotonic()
        self.status.set(label)
        if activity is None:
            self.progress.pack(side="right", padx=12)
            _update_progress_bar(self.progress, -1)
        else:
            activity.start(label)
        future = self.pool.submit(work, lambda name, percent: self.events.put((name, percent)))

        def poll():
            worker_done = future.done()
            while not self.events.empty():
                phase, percent = self.events.get_nowait()
                if activity is None:
                    self.status.set(phase)
                    _update_progress_bar(self.progress, percent)
                else:
                    activity.report(phase, percent)
            elapsed = monotonic() - started
            if activity is not None:
                activity.tick(elapsed)
            if not worker_done:
                self.root.after(50, poll)
                return
            self.busy = False
            if activity is None:
                self.progress.stop()
                self.progress.configure(mode="determinate", value=0)
                self.progress.pack_forget()
            self.status.set("Ready")
            try:
                result = future.result()
            except Exception as error:
                self.status.set("Operation failed")
                if activity is not None:
                    activity.finish(elapsed, failed=True)
                parent = self.root
                if activity is not None and activity.winfo_exists():
                    parent = activity.winfo_toplevel()
                messagebox.showerror("CSV Explorer", str(error), parent=parent)
            else:
                if activity is not None:
                    activity.finish(elapsed, failed=False)
                done(result)
            finally:
                if finished is not None:
                    finished()

        self.root.after(50, poll)

    def open(self, with_options=False):
        if self.busy:
            return
        path = filedialog.askopenfilename(
            parent=self.root, title="Open CSV or delimited file",
            filetypes=[("Delimited text", "*.csv *.tsv *.txt *.psv *.dat"), ("All files", "*")],
        )
        if not path:
            return
        options = {}
        if with_options:
            options = FormatDialog(self.root, "CSV format").result
            if options is None:
                return
        def open_source(progress):
            try:
                return self.catalog.open(path, progress, confirm_delimiter=True, **options)
            except DelimiterChoice as choice:
                return choice

        def opened(result):
            if isinstance(result, DelimiterChoice):
                chosen = FormatDialog(self.root, "Choose pipe delimiter", result.options).result
                if chosen is not None:
                    self.submit(
                        "Opening CSV", lambda p: self.catalog.open(path, p, **chosen),
                        self.show_file,
                    )
            else:
                self.show_file(result)

        self.submit("Opening CSV", open_source, opened)

    def _data_tab(self, ref):
        tab = self.data_tabs.get(ref.name)
        if tab is None:
            tab = DataTab(self, ref)
            self.data_tabs[ref.name] = tab
            self.tabs.add(tab, text=f"Data {ref.name}")
            tab.reset()
        return tab

    def show_file(self, ref):
        if ref.name not in self.sources:
            self.sources[ref.name] = ref
            self.source_list.insert(
                "", "end", iid=ref.name, values=(ref.name, Path(ref.source_path).name)
            )
            count = len(self.sources)
            self.file_count.set(f"{count} {'file' if count == 1 else 'files'} open")
        self.source_list.selection_set(ref.name)
        self._data_tab(ref)
        if ref.name in self.sql_tabs:
            tab = self.sql_tabs[ref.name]
            self.tabs.select(tab)
            tab.editor.text.focus_set()
        else:
            blank = next((
                tab for tab in self.tabs.winfo_children()
                if isinstance(tab, SqlTab) and tab.source is None
                and not tab.editor.text.get("1.0", "end-1c").strip()
            ), None)
            self.new_sql(ref)
            if blank is not None:
                blank.destroy()

    def new_sql(self, source=None):
        if source is None and self.tabs.select():
            current = self.root.nametowidget(self.tabs.select())
            source = current.ref if isinstance(current, DataTab) else current.source
        tab = SqlTab(self, source)
        self.tabs.add(tab, text=f"SQL {source.name}" if source else "SQL")
        self.tabs.select(tab)
        tab.editor.text.focus_set()
        if source is not None:
            self.sql_tabs.setdefault(source.name, tab)
        return tab

    def close_tab(self):
        if self.busy or not self.tabs.select():
            return
        tab = self.root.nametowidget(self.tabs.select())
        if isinstance(tab, DataTab):
            self.data_tabs.pop(tab.ref.name, None)
        elif tab.source is not None and self.sql_tabs.get(tab.source.name) is tab:
            self.sql_tabs.pop(tab.source.name)
        tab.destroy()

    def save(self, ref, key_column, key, values, status, *, activity=None, selected=None):
        def done(changed):
            if not changed:
                status.set("Values already match")
                return
            if selected:
                status.set(f"Saved data row {selected.number:,}")
            else:
                status.set(f"Saved a row in {ref.name}")
            tab = self.data_tabs.get(ref.name)
            if tab is not None:
                if selected is not None:
                    cell = selected.number - tab.offset - 1, next(iter(values))
                    tab.load(tab.offset, tab.history, selected_cell=cell)
                else:
                    tab.reset()

        self.submit(
            "Saving CSV update", lambda p: self.catalog.update(
                ref, key_column, key, values, p, selected=selected
            ),
            done, activity=activity,
        )

    def export(self, sql, params, status, parent=None, *, activity=None):
        return self.export_to_file(
            lambda path, p: self.catalog.export(sql, params, path, p),
            lambda count: status.set(f"Exported {count:,} rows"), parent=parent, activity=activity,
        )

    def export_to_file(self, write, done, *, parent=None, activity=None, finished=None):
        if self.busy:
            return False
        path = filedialog.asksaveasfilename(
            parent=parent or self.root, defaultextension=".csv", filetypes=[("CSV", "*.csv")]
        )
        if not path:
            return False
        self.submit(
            "Exporting CSV", lambda p: write(path, p), done, activity=activity, finished=finished
        )
        return True

    def close(self):
        if self.busy:
            self.status.set("Finish the current operation before closing.")
            return
        self.pool.submit(self.catalog.close).result()
        self.pool.shutdown()
        self.root.destroy()


def build_executable():
    if sys.platform != "win32":
        raise SystemExit("Run the Windows build on Windows.")
    entry = Path(__file__).resolve()
    root = entry.parent
    output = root / "dist" / "windows"
    with tempfile.TemporaryDirectory(prefix="csv-explorer-icon-") as directory:
        icon = Path(directory) / "csv_explorer.ico"
        icon.write_bytes(base64.b64decode(_ICON))
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--windowed",
            "--name", "CSV Explorer", "--distpath", str(output),
            "--specpath", str(root / "build"), "--icon", str(icon), str(entry),
        ], cwd=root, check=True)
    print(output / "CSV Explorer.exe")


def main():
    if sys.argv[1:] == ["--build-exe"] and not getattr(sys, "frozen", False):
        build_executable()
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
