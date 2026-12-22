# Check `/analyze` run health offline

> **Research use only.** Use synthetic, PHI-free snapshots. This checks the shape of
> stored audit records, not clinical correctness, safety or readiness for deployment.

Did every saved run finish in a terminal state with the right escalation flag?
For example, an `ERROR` is a failed run but **not** an inconsistent record when
`escalated` is true. The CLI counts it separately from `ESCALATE`.

[Langfuse custom dashboards](https://langfuse.com/docs/metrics/features/custom-dashboards)
illustrate how to compare total observations with errors. Here the unit is one
persisted run. You need no telemetry service, SDK, API key or network connection.

![The CLI reports five synthetic runs and exits 1 for two inconsistent rows](../../assets/audit_health_demo.gif)

## Try it with five synthetic rows

From the repository root, use Python 3.10–3.12 with SQLite 3.30 or later. No install
is needed: run `export PYTHONPATH=src` in your shell, then paste the following
into Python or save it as `example.py` and run `python example.py`. Only the
example creates a database. It refuses to overwrite an existing file and removes
its own fixture when done.

```python
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

path = Path("results/audit-health-demo.db")
path.touch(exist_ok=False)
try:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE audit_log (state_reached TEXT, escalated BOOLEAN)")
        rows = [("OUTPUT", 0), ("ESCALATE", 1), ("ERROR", 1), ("ERROR", 0), ("INTAKE", 0)]
        db.executemany("INSERT INTO audit_log VALUES (?, ?)", rows)
    command = [sys.executable, "-m", "medagent.audit_health", str(path)]
    result = subprocess.run(command)
    print("exit:", result.returncode)
    assert result.returncode == 1
finally:
    path.unlink()
```

Expect `runs: 5`, `output: 1`, `escalate: 1`, `error: 2`, `unknown_state: 1`,
`invalid_flag: 0`, `escalation_mismatch: 1` and `inconsistent_runs: 2` in the JSON.
The fourth row has an `ERROR` without escalation; `INTAKE` in the fifth row is
not terminal. Remove those two tuples and change the assertion to `== 0` to
see a consistent snapshot that still includes a failed run.

## Check a saved snapshot

Use a trusted, local, **standalone and unchanging** SQLite file. Stop writers and
let pending audit tasks finish, or obtain a consistent standalone backup with
SQLite's backup API. Never copy just the main file from a live WAL database.
Do not delete journal files to bypass the check. With the package installed
or `PYTHONPATH` set as above, pass a filesystem path, not a database URL:

```bash
python -m medagent.audit_health snapshot.db
```

The command opens the file with `mode=ro&immutable=1` and never initializes the
service or creates tables or journal files. Immutable mode assumes there are no
concurrent changes. The CLI rejects adjacent `-wal`, `-shm` or `-journal` files;
it cannot detect an incomplete copy. It reads schema metadata and aggregates
only the stored `audit_log.state_reached` and `audit_log.escalated` columns.
It never selects queries, sessions, model names, patient data or reasoning.
Unknown values are counted, not printed. Treat even aggregate counts as private.

## Interpret the result

| JSON field | What it counts |
|---|---|
| `runs` | All rows in `audit_log`, not distinct sessions or HTTP requests. |
| `output`, `escalate`, `error` | Exact `OUTPUT`, `ESCALATE`, `ERROR` states, even if the flag is wrong. Expected integer flags are `0`, `1`, `1` respectively. |
| `unknown_state` | Other values, including intermediate states, wrong case and nulls. |
| `invalid_flag` | Anything other than SQLite integers `0` and `1`, including nulls. |
| `escalation_mismatch` | Known terminal states with a valid but opposite flag. |
| `inconsistent_runs` | Rows with any of the above three problems, counted once even if two fields are invalid. |

Use the exit status to gate an offline research job:

- **0:** consistent, including an empty table. Check `runs` and `error` separately
  if you require data or want to detect failed runs.
- **1:** inconsistent records. JSON is still written to stdout. Compare the synthetic
  producer or export against the [state machine](../../src/medagent/agent/state_machine.py)
  and [audit writer](../../src/medagent/agent/audit.py); this tool makes no repairs.
- **2:** usage or input error. Check the path, permissions, SQLite version, sidecars
  and schema. The two fields must be ordinary columns, not a view or generated
  expressions. Database errors omit paths, raw values and exception details.

The check scans the whole audit table. It cannot detect rejected requests,
timeouts, unpersisted runs or dropped writes. It does not inspect MCP JSONL,
CDS Hooks, other audit tables or PostgreSQL, or change agent behavior.

To reproduce the GIF from this example, run
`uv run --no-project --with pillow python scripts/render_guide_demos.py docs/guides/AUDIT_HEALTH_GUIDE.md`.
The guide renderer passes the captured transcript to `scripts/render_transcript_gif.py`.
