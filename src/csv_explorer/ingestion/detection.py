"""Encoding and delimiter detection for delimited text files.

Detection reads only a small head sample, so very large files
(1 GB - 50 GB) never need to be loaded into memory.
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass
from io import StringIO
from typing import Optional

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
