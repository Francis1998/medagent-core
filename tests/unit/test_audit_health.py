"""Exercise the offline run-health CLI against synthetic SQLite snapshots."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest


def run_cli(path: Path) -> subprocess.CompletedProcess[str]:
    """Run the documented entry point without importing the service."""
    return subprocess.run(
        [sys.executable, "-m", "medagent.audit_health", str(path)],
        text=True,
        capture_output=True,
        check=False,
    )


def snapshot(path: Path, rows: list[tuple[object, object]]) -> None:
    """Create a minimal audit table with a trap for accidental SELECT *."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE audit_log (state_reached TEXT COLLATE NOCASE, escalated)")
        db.executemany("INSERT INTO audit_log (state_reached, escalated) VALUES (?, ?)", rows)
        db.execute(
            "ALTER TABLE audit_log ADD COLUMN query_text TEXT "
            "GENERATED ALWAYS AS (abs(-9223372036854775808)) VIRTUAL"
        )


def test_terminal_contract_and_snapshot_unchanged(tmp_path: Path) -> None:
    """ERROR counts separately but, like ESCALATE, must have its flag set."""
    path = tmp_path / "synthetic ?#%.db"
    snapshot(path, [("OUTPUT", 0), ("ESCALATE", 1), ("ERROR", 1), ("ERROR", 1)])
    before = path.read_bytes()
    result = run_cli(path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "runs": 4,
        "output": 1,
        "escalate": 1,
        "error": 2,
        "unknown_state": 0,
        "invalid_flag": 0,
        "escalation_mismatch": 0,
        "inconsistent_runs": 0,
    }
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_invalid_pairs_count_each_row_once_without_echoing_values(tmp_path: Path) -> None:
    """Nonterminal states and malformed flags are not ordinary mismatches."""
    path = tmp_path / "synthetic.db"
    snapshot(
        path,
        [
            ("ERROR", 0),
            ("ESCALATE", 0),
            ("OUTPUT", 1),
            ("SAFETY_CHECK", 0),
            ("output", 0),
            ("synthetic-private", "synthetic-private"),
            (None, None),
            ("OUTPUT", 2),
            ("ERROR", "1"),
            ("ERROR", 1),
        ],
    )
    result = run_cli(path)
    assert result.returncode == 1
    assert result.stderr == ""
    assert json.loads(result.stdout) == {
        "runs": 10,
        "output": 2,
        "escalate": 1,
        "error": 3,
        "unknown_state": 4,
        "invalid_flag": 4,
        "escalation_mismatch": 3,
        "inconsistent_runs": 9,
    }


def test_empty_table(tmp_path: Path) -> None:
    """A zero-row snapshot is not an input error."""
    path = tmp_path / "empty.db"
    snapshot(path, [])
    result = run_cli(path)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["runs"] == 0 and not any(report.values())


@pytest.mark.parametrize("kind", ["missing", "corrupt", "missing-column", "view", "derived", "wal"])
def test_unusable_inputs_fail_closed(tmp_path: Path, kind: str) -> None:
    """Do not create missing files, follow views, ignore WAL data or leak errors."""
    path = tmp_path / "synthetic-private.db"
    if kind == "corrupt":
        path.write_bytes(b"synthetic-private")
    elif kind == "wal":
        snapshot(path, [])
        Path(f"{path}-wal").touch()
    elif kind != "missing":
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE source (query_text TEXT)")
            if kind == "view":
                db.execute(
                    "CREATE VIEW audit_log AS SELECT query_text AS state_reached, "
                    "0 AS escalated FROM source"
                )
            elif kind == "derived":
                db.execute(
                    "CREATE TABLE audit_log (query_text TEXT, escalated, "
                    "state_reached AS (query_text))"
                )
            else:
                db.execute("CREATE TABLE audit_log (state_reached TEXT)")
    result = run_cli(path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert "snapshot" in result.stderr
    assert "synthetic-private" not in result.stderr
    assert path.exists() == (kind != "missing")
