"""Read-only access to the existing VYAPAAR SQLite database."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Sequence


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _configured_path(variable: str, default: Path) -> Path:
    value = os.environ.get(variable, "").strip()
    if not value:
        return default.resolve()
    configured = Path(value).expanduser()
    if not configured.is_absolute():
        configured = PROJECT_ROOT / configured
    return configured.resolve()


def database_path() -> Path:
    return _configured_path("VYAPAAR_DB_PATH", PROJECT_ROOT / "sme_data.db")


def ledger_workbook_path() -> Path:
    return _configured_path(
        "VYAPAAR_LEDGER_XLSX",
        PROJECT_ROOT / "data" / "ledger.xlsx",
    )


@contextmanager
def open_readonly_database(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open an existing SQLite file without permitting database writes."""
    resolved = (path or database_path()).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"SQLite database not found: {resolved}")

    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        yield connection
    finally:
        connection.close()


def select_rows(
    connection: sqlite3.Connection,
    statement: str,
    parameters: Sequence[object] = (),
) -> list[sqlite3.Row]:
    """Execute an application-owned SELECT statement with bound values."""
    if not statement.lstrip().lower().startswith("select "):
        raise ValueError("Only fixed SELECT statements are permitted.")
    return list(connection.execute(statement, parameters).fetchall())
