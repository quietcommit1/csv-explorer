"""Errors raised by the CSV ingestion layer."""

from __future__ import annotations


class IngestionError(Exception):
    """Raised when a file cannot be ingested or inspected."""
