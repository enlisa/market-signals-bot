"""
Safe read-only SQLite URIs for the manual analysis tools.

A path put into a `file:` URI as-is is parsed by SQLite: '#' ends the path,
'?' starts the parameters, '%' starts an escape. A database directory such
as `we#ird` or `a?b` would then open the WRONG file (creating an empty one),
and `mode=ro` could be swallowed as part of a path. These helpers encode
the path and let the caller prove which file was really opened.

stdlib only; no database, Telegram or strategy access.
"""

from pathlib import Path
from urllib.parse import quote


class OpenedDatabaseMismatch(Exception):
    """SQLite opened a file other than the one that was requested."""


def readonly_uri(path, query="mode=ro"):
    """`file:<percent-encoded absolute path>?<query>` (query is trusted)."""
    resolved = Path(path).resolve()
    return f"file:{quote(str(resolved), safe='/')}?{query}"


def verify_opened(conn, path):
    """
    Ask SQLite which file `conn` really has open and require it to be
    `path`. On a mismatch the connection is closed and
    OpenedDatabaseMismatch is raised.
    """
    row = conn.execute("PRAGMA database_list").fetchone()
    opened = row[2] if row else None

    if not opened or Path(opened).resolve() != Path(path).resolve():
        conn.close()
        raise OpenedDatabaseMismatch(
            "the opened database differs from the requested file")
