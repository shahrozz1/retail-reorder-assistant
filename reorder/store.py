"""The store's database, opened so that nothing can change it.

The assistant writes its own SQL, so every query it sends is treated as untrusted. Three locks keep it safe:
  1. The database file is opened read-only, so INSERT, UPDATE, DELETE and DROP all fail.
  2. External access is off, so a query can't read or write other files on the computer (COPY, read_csv, ATTACH).
  3. The settings are locked, so a query can't turn 1 or 2 back on.
On top of that, run_select() only accepts a single SELECT statement and stops any query that runs longer than 10 seconds.
"""

import threading
from datetime import date
from pathlib import Path

import duckdb

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "store.duckdb"
MAX_ROWS = 50
TIMEOUT_SECONDS = 10


class QueryError(Exception):
    """A query the assistant sent was refused or failed. The message goes back to it so it can fix the query."""


_databases: dict[Path, duckdb.DuckDBPyConnection] = {}


def connect(path: Path = DB_PATH) -> duckdb.DuckDBPyConnection:
    """A connection of its own for each caller (each chat in the web app), all sharing one locked database."""
    if path not in _databases:
        db = duckdb.connect(str(path), read_only=True, config={"enable_external_access": False})
        db.execute("SET lock_configuration = true")
        _databases[path] = db
    return _databases[path].cursor()


def as_of(con: duckdb.DuckDBPyConnection) -> date:
    """The store's 'today': the last day the data covers (Dec 31, 2025)."""
    return con.execute("SELECT max(snapshot_date) FROM daily_inventory").fetchone()[0]


def run_select(con: duckdb.DuckDBPyConnection, sql: str, max_rows: int = MAX_ROWS) -> dict:
    """Runs one SELECT and returns its columns and up to max_rows rows."""
    try:
        statements = duckdb.extract_statements(sql)
    except duckdb.Error as e:
        raise QueryError(f"SQL syntax error: {e}") from None
    if len(statements) != 1:
        raise QueryError("Send exactly one SQL statement.")
    if statements[0].type != duckdb.StatementType.SELECT:
        raise QueryError("Only SELECT queries are allowed. The database is read-only.")

    timer = threading.Timer(TIMEOUT_SECONDS, con.interrupt)
    timer.start()
    try:
        cursor = con.execute(sql)
        columns = [d[0] for d in cursor.description]
        rows = cursor.fetchmany(max_rows + 1)
    except duckdb.InterruptException:
        raise QueryError(f"The query took longer than {TIMEOUT_SECONDS} seconds and was stopped.") from None
    except duckdb.Error as e:
        raise QueryError(str(e).split("\n")[0]) from None
    finally:
        timer.cancel()

    return {
        "columns": columns,
        "rows": [[_plain(v) for v in row] for row in rows[:max_rows]],
        "truncated": len(rows) > max_rows,
    }


def _plain(value):
    """Turns database values (Decimal, date) into plain JSON values."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, date):
        return value.isoformat()
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return str(value)
