"""DuckDB connection settings tuned for an 8 GB laptop."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import duckdb

DEFAULT_MEMORY_LIMIT = os.environ.get("AML_DUCKDB_MEMORY", "2GB")
DEFAULT_THREADS = int(os.environ.get("AML_DUCKDB_THREADS", "2"))


def connect(
    database: str | Path = ":memory:",
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
    temp_dir: str | Path | None = None,
) -> duckdb.DuckDBPyConnection:
    """Open DuckDB with a memory cap, few threads and on-disk spilling."""
    con = duckdb.connect(str(database))
    temp_dir = Path(temp_dir) if temp_dir else Path(tempfile.gettempdir()) / "aml_triage_duckdb"
    temp_dir.mkdir(parents=True, exist_ok=True)
    con.execute(f"SET memory_limit = '{memory_limit}'")
    con.execute(f"SET threads = {int(threads)}")
    con.execute(f"SET temp_directory = '{temp_dir.as_posix()}'")
    con.execute("SET preserve_insertion_order = true")
    return con


def q(path: str | Path) -> str:
    """Quote a path for use inside a SQL string literal."""
    return "'" + str(path).replace("'", "''") + "'"
