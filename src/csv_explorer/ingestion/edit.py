"""Rewrite selected fields in a uniquely keyed record."""

from __future__ import annotations

import csv
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from io import TextIOWrapper
from pathlib import Path

from csv_explorer.ingestion.reader import Progress, TableRef, fingerprint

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
