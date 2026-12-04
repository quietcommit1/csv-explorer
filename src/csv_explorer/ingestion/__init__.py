"""CSV ingestion: streaming, DuckDB-backed file opening with detection.

Opened files are registered as DuckDB views over their source, so the full
dataset is never loaded into RAM. Every column is exposed as VARCHAR by
default (project section 7).
"""

from csv_explorer.ingestion.detection import (
    DEFAULT_DELIMITERS,
    DEFAULT_ESCAPE,
    DEFAULT_QUOTE,
    DelimiterResult,
    EncodingResult,
    detect_delimiter,
    detect_encoding,
)
from csv_explorer.ingestion.errors import IngestionError
from csv_explorer.ingestion.reader import (
    DEFAULT_MEMORY_LIMIT,
    ColumnInfo,
    DuckDBCatalog,
    OpenOptions,
    TableRef,
)

__all__ = [
    "DEFAULT_DELIMITERS",
    "DEFAULT_ESCAPE",
    "DEFAULT_QUOTE",
    "DEFAULT_MEMORY_LIMIT",
    "DelimiterResult",
    "EncodingResult",
    "ColumnInfo",
    "DuckDBCatalog",
    "IngestionError",
    "OpenOptions",
    "TableRef",
    "detect_delimiter",
    "detect_encoding",
]
