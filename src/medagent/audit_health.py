"""Offline consistency check for a standalone SQLite /analyze audit snapshot."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

# Keep unrecognized values inside SQLite. NULL means the field cannot be
# compared against the terminal contract, not that the escalation flag is off.
_SUMMARY = """
WITH classified AS (
    SELECT CASE WHEN state_reached COLLATE BINARY IN ('OUTPUT', 'ESCALATE', 'ERROR')
                THEN state_reached END AS terminal,
           CASE WHEN typeof(escalated) = 'integer' AND escalated IN (0, 1)
                THEN escalated END AS flag
    FROM main.audit_log
)
SELECT count(*) AS runs,
       count(*) FILTER (WHERE terminal = 'OUTPUT') AS output,
       count(*) FILTER (WHERE terminal = 'ESCALATE') AS escalate,
       count(*) FILTER (WHERE terminal = 'ERROR') AS error,
       count(*) - count(terminal) AS unknown_state,
       count(*) - count(flag) AS invalid_flag,
       count(*) FILTER (WHERE flag != (terminal != 'OUTPUT')) AS escalation_mismatch,
       count(*) - count(*) FILTER (WHERE flag = (terminal != 'OUTPUT')) AS inconsistent_runs
FROM classified
"""


def summarize(path: Path) -> dict[str, int]:
    """Count terminal states and malformed pairs without opening a writer."""
    path = path.resolve(strict=True)
    # Immutable mode never creates SQLite sidecars, but ignores pending changes.
    if not path.is_file() or any(
        Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ValueError("Expected a standalone snapshot")

    uri = path.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA trusted_schema = OFF")
        # A view or a generated column could read other fields under these names.
        table = db.execute(
            "SELECT 1 FROM main.sqlite_master "
            "WHERE type = 'table' AND name = 'audit_log' AND rootpage > 0"
        ).fetchone()
        if not table:
            raise ValueError("Expected an audit table")
        columns = {row[1] for row in db.execute("PRAGMA main.table_xinfo(audit_log)") if not row[6]}
        if not {"state_reached", "escalated"} <= columns:
            raise ValueError("Expected stored audit fields")

        db.row_factory = sqlite3.Row
        return dict(db.execute(_SUMMARY).fetchone())


def main(argv: Sequence[str] | None = None) -> int:
    """Print aggregate JSON; exit 1 for inconsistencies or 2 for input errors."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="closed, standalone SQLite database file")
    args = parser.parse_args(argv)
    try:
        report = summarize(args.snapshot)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        print("Cannot read a standalone SQLite audit snapshot.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 1 if report["inconsistent_runs"] else 0


if __name__ == "__main__":
    sys.exit(main())
