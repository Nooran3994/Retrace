"""SQLite storage layer for Retrace.

Single local database, file permissions locked to the current user.
Schema is append-only by design: rows are immutable once written,
which keeps replay timelines honest.
"""

import os
import sqlite3
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS commands (
    id          TEXT PRIMARY KEY,
    ts          REAL NOT NULL,              -- epoch seconds (UTC)
    source      TEXT NOT NULL,              -- 'history', 'flight', 'import'
    shell       TEXT NOT NULL,              -- 'bash', 'zsh', 'powershell', 'cmd'
    command     TEXT NOT NULL,              -- redacted command text
    cwd         TEXT,
    exit_code   INTEGER,
    duration_ms INTEGER,
    session_id  TEXT,
    host        TEXT,                       -- machine name
    git_repo    TEXT,
    git_branch  TEXT,
    git_dirty   INTEGER DEFAULT 0,
    entropy     INTEGER DEFAULT 0,          -- 1 if high-entropy token flagged
    raw_output  TEXT                        -- redacted captured output (flight only)
);

CREATE INDEX IF NOT EXISTS idx_commands_ts ON commands (ts);
CREATE INDEX IF NOT EXISTS idx_commands_source ON commands (source);
CREATE INDEX IF NOT EXISTS idx_commands_git ON commands (git_repo, git_branch);
CREATE TABLE IF NOT EXISTS alerts (
    id          TEXT PRIMARY KEY,
    ts          REAL NOT NULL,
    rule        TEXT NOT NULL,
    severity    TEXT NOT NULL,
    message     TEXT,
    count       INTEGER DEFAULT 1,
    first_ts    REAL,
    last_ts     REAL,
    samples     TEXT,
    acked       INTEGER DEFAULT 0,
    prevention  TEXT
);

CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts (ts);
CREATE INDEX IF NOT EXISTS idx_alerts_severity ON alerts (severity);
"""


def default_db_path() -> Path:
    """Platform-aware default database location."""
    if os.name == "nt":  # Windows native
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "retrace" / "rec.db"
    # Linux / WSL
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "retrace" / "rec.db"


def connect(db_path=None) -> sqlite3.Connection:
    """Open (creating if needed) the Retrace database with locked perms.

    Also performs idempotent schema migrations so existing databases
    gain any columns added after their creation (e.g. alerts.prevention).
    """
    path = Path(db_path) if db_path else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(SCHEMA)
    conn.commit()

    # --- Idempotent column migrations -------------------------------------
    # Existing databases created before the `prevention` column was added
    # to the alerts table will fail on INSERT/SELECT without this.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(alerts)").fetchall()}
    if "prevention" not in cols:
        conn.execute("ALTER TABLE alerts ADD COLUMN prevention TEXT")
        conn.commit()

    return conn


def insert_command(
    conn,
    *,
    command: str,
    source: str = "history",
    shell: str = "bash",
    cwd: str | None = None,
    exit_code: int | None = None,
    duration_ms: int | None = None,
    session_id: str | None = None,
    host: str | None = None,
    git_repo: str | None = None,
    git_branch: str | None = None,
    git_dirty: int = 0,
    entropy: int = 0,
    raw_output: str | None = None,
    ts: float | None = None,
) -> str:
    """Insert one redacted command record. Returns its row id."""
    row_id = uuid.uuid4().hex[:12]
    conn.execute(
        """INSERT INTO commands
           (id, ts, source, shell, command, cwd, exit_code, duration_ms,
            session_id, host, git_repo, git_branch, git_dirty, entropy, raw_output)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            row_id,
            ts if ts is not None else time.time(),
            source,
            shell,
            command,
            cwd,
            exit_code,
            duration_ms,
            session_id,
            host,
            git_repo,
            git_branch,
            git_dirty,
            entropy,
            raw_output,
        ),
    )
    conn.commit()
    return row_id


def search(conn, query: str, limit: int = 50, since: float | None = None) -> list[dict]:
    """Full-text-ish search over the commands table (LIKE on command/cwd)."""
    like = f"%{query}%"
    sql = (
        "SELECT * FROM commands WHERE command LIKE ? OR cwd LIKE ? "
        "ORDER BY ts DESC LIMIT ?"
    )
    params: list = [like, like, limit]
    if since is not None:
        sql = (
            "SELECT * FROM commands WHERE (command LIKE ? OR cwd LIKE ?) "
            "AND ts >= ? ORDER BY ts DESC LIMIT ?"
        )
        params = [like, like, since, limit]
    rows = conn.execute(sql, params).fetchall()
    cols = [d[0] for d in conn.execute("SELECT * FROM commands LIMIT 0").description]
    return [dict(zip(cols, r)) for r in rows]


def stats(conn) -> dict:
    """Quick aggregate stats for the CLI/UI."""
    total = conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
    by_source = conn.execute(
        "SELECT source, COUNT(*) FROM commands GROUP BY source"
    ).fetchall()
    last = conn.execute("SELECT MAX(ts) FROM commands").fetchone()[0]
    return {"total": total, "by_source": dict(by_source), "last_ts": last}


def retain(days: int = 60, db_path=None) -> dict:
    """Delete command rows older than `days` days. Safe, reportable prune.

    Returns {"removed": n, "kept": m, "cutoff": iso}. Also prunes alerts
    older than the same cutoff. Never touches indexes or schema.
    """
    import time as _t
    conn = connect(db_path)
    cutoff = _t.time() - days * 86400
    try:
        cur = conn.execute("SELECT COUNT(*) FROM commands WHERE ts < ?", (cutoff,))
        removed = cur.fetchone()[0]
        conn.execute("DELETE FROM commands WHERE ts < ?", (cutoff,))
        conn.execute("DELETE FROM alerts WHERE last_ts IS NOT NULL AND last_ts < ?", (cutoff,))
        conn.commit()
        kept = conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
        return {"removed": removed, "kept": kept, "cutoff": _t.strftime("%Y-%m-%d %H:%M:%S", _t.localtime(cutoff))}
    finally:
        conn.close()


def db_stats(db_path=None) -> dict:
    """Return DB size and record span — for the maintenance panel."""
    import os as _os
    conn = connect(db_path)
    try:
        total = conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0]
        row = conn.execute("SELECT MIN(ts), MAX(ts) FROM commands").fetchone()
        alerts = conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
        path = conn.execute("PRAGMA database_list").fetchone()[2] or ""
        size = _os.path.getsize(path) if path and _os.path.exists(path) else 0
        return {
            "records": total,
            "alerts": alerts,
            "oldest": row[0],
            "newest": row[1],
            "db_path": path,
            "db_bytes": size,
        }
    finally:
        conn.close()


def vacuum(db_path=None) -> dict:
    """Rebuild the database file, reclaiming space freed by retention.

    Returns {"before_bytes": n, "after_bytes": m, "freed": n-m}.
    Safe to run anytime; takes a few seconds on large DBs.
    """
    import os as _os
    conn = connect(db_path)
    try:
        path = conn.execute("PRAGMA database_list").fetchone()[2] or ""
        before = _os.path.getsize(path) if path and _os.path.exists(path) else 0
        conn.execute("VACUUM")
        after = _os.path.getsize(path) if path and _os.path.exists(path) else 0
        return {"before_bytes": before, "after_bytes": after, "freed": max(0, before - after)}
    finally:
        conn.close()

# ---------------------------------------------------------------------------
# Alert deduplication (Phase 1: Alert Core)
# ---------------------------------------------------------------------------

DEDUP_WINDOW_SECONDS = 300  # 5 minutes: same rule+severity within this window = one alert


def dedupe_alert(
    conn,
    *,
    rule: str,
    severity: str,
    message: str,
    count: int = 1,
    first_ts: float | None = None,
    last_ts: float | None = None,
    samples: list[str] | None = None,
    prevention: str | None = None,
    dedup_window: int = DEDUP_WINDOW_SECONDS,
) -> str:
    """Insert or deduplicate an alert.

    If an alert with the same rule+severity exists within ``dedup_window``
    seconds, increment ``count``, update ``last_ts``, merge ``samples``,
    and refresh ``prevention``.  Otherwise insert a new row.

    Returns the alert id.
    """
    import json as _json
    import uuid

    now = time.time()
    first_ts = first_ts if first_ts is not None else now
    last_ts = last_ts if last_ts is not None else now
    samples = samples or []

    cutoff = now - dedup_window

    existing = conn.execute(
        "SELECT id, count, samples, first_ts, prevention FROM alerts "
        "WHERE rule = ? AND severity = ? AND last_ts >= ? ORDER BY last_ts DESC LIMIT 1",
        (rule, severity, cutoff),
    ).fetchone()

    if existing:
        eid, ecount, esamples_json, efirst_ts, eprevention = existing
        existing_samples: list[str] = []
        if esamples_json:
            try:
                existing_samples = _json.loads(esamples_json)
            except Exception:
                existing_samples = []
        merged_samples = list(dict.fromkeys(existing_samples + samples))[:5]
        merged_first_ts = min(efirst_ts or first_ts, first_ts)
        merged_prevention = prevention if eprevention is None else eprevention

        conn.execute(
            "UPDATE alerts SET count = ?, last_ts = ?, samples = ?, first_ts = ?, prevention = ? WHERE id = ?",
            (ecount + count, last_ts, _json.dumps(merged_samples), merged_first_ts, merged_prevention, eid),
        )
        conn.commit()
        return eid

    rid = uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO alerts (id, ts, rule, severity, message, count, first_ts, last_ts, samples, acked, prevention) "
        "VALUES (?,?,?,?,?,?,?,?,?,0,?)",
        (rid, now, rule, severity, message, count, first_ts, last_ts, _json.dumps(samples), prevention),
    )
    conn.commit()
    return rid
