"""Materialized summary tables for Retrace — instant analytics at any DB size.

Problem: the dashboard and reports run 5-10 full-table GROUP BY aggregations
over the raw ``commands`` table. At ~1M rows that is 10-20s per cold load.

Fix: pre-aggregate commands into per-hour rollup tables, refreshed
incrementally (only rows newer than the last processed timestamp are folded
in). After the one-time backfill, every dashboard/report query reads only
the small summary tables — milliseconds at any scale.

Design (dimension-specific rollups):
  summary_ts      (hour)                     -> count           : series, hourly, weekday, heatmap, global total
  summary_usage   (hour, cmd_name)           -> count           : command usage distribution
  summary_src     (hour, source)             -> count           : by-source
  summary_shell   (hour, shell)              -> count           : by-shell
  summary_exit    (hour, exit_code)          -> count           : failures / exit-code distribution
  summary_ent     (hour, entropy)            -> count           : entropy flags
  summary_dir     (hour, cwd)                -> count           : working directories
  summary_git     (hour, repo, branch, dirty)-> count           : git activity
  summary_dur     (hour, bucket)             -> count           : duration histogram (50ms buckets)
  summary_cmd_day (day, command)             -> count           : exact top commands (pruned ~400 days)

Each table's leading column is ``hour`` so window scans use the PK prefix
and stay tiny. Rows collapse hard: 200k commands in 30 days -> ~720 hour
rows for series, a few thousand for usage — not 158k.

Same shapes: the summary_* query functions return the exact dict/list
shapes the dashboard and reports already consume, so webui/reports switch
over with zero client changes.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .analytics import _first_token, _zero_fill

_SUMMARY_SCHEMA = """
CREATE TABLE IF NOT EXISTS summary_ts (
    hour    INTEGER PRIMARY KEY,
    count   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS summary_usage (
    hour     INTEGER NOT NULL,
    cmd_name TEXT NOT NULL DEFAULT '',
    count    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, cmd_name)
);
CREATE TABLE IF NOT EXISTS summary_src (
    hour    INTEGER NOT NULL,
    source  TEXT NOT NULL DEFAULT '',
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, source)
);
CREATE TABLE IF NOT EXISTS summary_shell (
    hour    INTEGER NOT NULL,
    shell   TEXT NOT NULL DEFAULT '',
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, shell)
);
CREATE TABLE IF NOT EXISTS summary_exit (
    hour      INTEGER NOT NULL,
    exit_code INTEGER NOT NULL DEFAULT -1,
    count     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, exit_code)
);
CREATE TABLE IF NOT EXISTS summary_ent (
    hour    INTEGER NOT NULL,
    entropy INTEGER NOT NULL DEFAULT 0,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, entropy)
);
CREATE TABLE IF NOT EXISTS summary_dir (
    hour    INTEGER NOT NULL,
    cwd     TEXT NOT NULL DEFAULT '',
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, cwd)
);
CREATE TABLE IF NOT EXISTS summary_git (
    hour      INTEGER NOT NULL,
    repo      TEXT NOT NULL DEFAULT '',
    branch    TEXT NOT NULL DEFAULT '',
    dirty     INTEGER NOT NULL DEFAULT 0,
    count     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, repo, branch, dirty)
);
CREATE TABLE IF NOT EXISTS summary_dur (
    hour    INTEGER NOT NULL,
    bucket  INTEGER NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hour, bucket)
);
CREATE TABLE IF NOT EXISTS summary_cmd_day (
    day     TEXT NOT NULL,
    command TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, command)
);
CREATE TABLE IF NOT EXISTS summary_hosts (
    host    TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS summary_sessions (
    session_id    TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS summary_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_EXIT_NULL = -1          # sentinel for NULL exit_code
_DUR_BUCKET_MS = 50      # histogram bucket width (ms)
_DUR_MAX_BUCKET = 20000  # cap: 1,000,000 ms
_CMD_RETAIN_DAYS = 400   # bound summary_cmd_day growth

_lock = threading.Lock()


def ensure_schema(conn) -> None:
    """Create summary tables if missing (idempotent)."""
    conn.executescript(_SUMMARY_SCHEMA)
    conn.commit()


def last_processed(conn) -> float:
    row = conn.execute("SELECT value FROM summary_meta WHERE key='last_ts'").fetchone()
    return float(row[0]) if row else 0.0


def _set_last(conn, ts: float) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('last_ts', ?)",
        (str(ts),),
    )
    conn.commit()


def refresh_summaries(conn, force: bool = False) -> int:
    """Fold new commands into the rollup tables. Returns hour-rows written.

    Safe on every dashboard request: if nothing new arrived it is a no-op
    (single MAX(ts) query). Guarded by a process-wide lock so concurrent
    requests never double-apply the same rows.
    """
    ensure_schema(conn)
    with _lock:
        last = 0.0 if force else last_processed(conn)
        max_ts = conn.execute("SELECT MAX(ts) FROM commands").fetchone()[0] or 0.0
        if max_ts <= last:
            return 0

        # SQL-based aggregation — orders of magnitude faster than Python row-by-row
        hour_expr = "CAST(ts / 3600 AS INTEGER)"

        conn.execute(
            f"INSERT INTO summary_ts (hour, count) "
            f"SELECT {hour_expr}, COUNT(*) FROM commands WHERE ts > ? "
            f"GROUP BY {hour_expr} "
            f"ON CONFLICT(hour) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_usage (hour, cmd_name, count) "
            f"SELECT {hour_expr}, lower(coalesce(substr(command, 1, instr(command || ' ', ' ') - 1), '')), COUNT(*) "
            f"FROM commands WHERE ts > ? AND command != '' "
            f"GROUP BY {hour_expr}, lower(coalesce(substr(command, 1, instr(command || ' ', ' ') - 1), '')) "
            f"ON CONFLICT(hour, cmd_name) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_src (hour, source, count) "
            f"SELECT {hour_expr}, coalesce(source, ''), COUNT(*) FROM commands WHERE ts > ? "
            f"GROUP BY {hour_expr}, coalesce(source, '') "
            f"ON CONFLICT(hour, source) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_shell (hour, shell, count) "
            f"SELECT {hour_expr}, coalesce(shell, ''), COUNT(*) FROM commands WHERE ts > ? "
            f"GROUP BY {hour_expr}, coalesce(shell, '') "
            f"ON CONFLICT(hour, shell) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_exit (hour, exit_code, count) "
            f"SELECT {hour_expr}, coalesce(exit_code, -1), COUNT(*) FROM commands WHERE ts > ? "
            f"GROUP BY {hour_expr}, coalesce(exit_code, -1) "
            f"ON CONFLICT(hour, exit_code) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_ent (hour, entropy, count) "
            f"SELECT {hour_expr}, CASE WHEN entropy = 1 THEN 1 ELSE 0 END, COUNT(*) FROM commands WHERE ts > ? "
            f"GROUP BY {hour_expr}, CASE WHEN entropy = 1 THEN 1 ELSE 0 END "
            f"ON CONFLICT(hour, entropy) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_dir (hour, cwd, count) "
            f"SELECT {hour_expr}, coalesce(cwd, ''), COUNT(*) FROM commands WHERE ts > ? "
            f"GROUP BY {hour_expr}, coalesce(cwd, '') "
            f"ON CONFLICT(hour, cwd) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_git (hour, repo, branch, dirty, count) "
            f"SELECT {hour_expr}, coalesce(git_repo, ''), coalesce(git_branch, ''), coalesce(git_dirty, 0), COUNT(*) "
            f"FROM commands WHERE ts > ? "
            f"GROUP BY {hour_expr}, coalesce(git_repo, ''), coalesce(git_branch, ''), coalesce(git_dirty, 0) "
            f"ON CONFLICT(hour, repo, branch, dirty) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_dur (hour, bucket, count) "
            f"SELECT {hour_expr}, MIN(CAST(coalesce(duration_ms, 0) / {_DUR_BUCKET_MS} AS INTEGER), {_DUR_MAX_BUCKET}), COUNT(*) "
            f"FROM commands WHERE ts > ? AND duration_ms IS NOT NULL AND duration_ms >= 0 "
            f"GROUP BY {hour_expr}, MIN(CAST(coalesce(duration_ms, 0) / {_DUR_BUCKET_MS} AS INTEGER), {_DUR_MAX_BUCKET}) "
            f"ON CONFLICT(hour, bucket) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        conn.execute(
            f"INSERT INTO summary_cmd_day (day, command, count) "
            f"SELECT strftime('%Y-%m-%d', ts, 'unixepoch'), command, COUNT(*) "
            f"FROM commands WHERE ts > ? AND command != '' "
            f"GROUP BY strftime('%Y-%m-%d', ts, 'unixepoch'), command "
            f"ON CONFLICT(day, command) DO UPDATE SET count=count+excluded.count",
            (last,),
        )

        cutoff = (datetime.now(timezone.utc) - timedelta(days=_CMD_RETAIN_DAYS)).strftime("%Y-%m-%d")
        conn.execute("DELETE FROM summary_cmd_day WHERE day < ?", (cutoff,))

        # Distinct hosts / sessions (idempotent upsert)
        conn.execute(
            "INSERT OR IGNORE INTO summary_hosts (host) "
            "SELECT DISTINCT host FROM commands WHERE ts > ? AND host IS NOT NULL AND host != ''",
            (last,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO summary_sessions (session_id) "
            "SELECT DISTINCT session_id FROM commands WHERE ts > ? AND session_id IS NOT NULL AND session_id != ''",
            (last,),
        )

        _set_last(conn, max_ts)

        # Cache overview aggregates in summary_meta so the dashboard never
        # scans the raw commands table for stat cards.
        total_row = conn.execute(
            "SELECT COALESCE(SUM(count),0) FROM summary_ts"
        ).fetchone()[0]
        with_exit_row = conn.execute(
            "SELECT COALESCE(SUM(count),0) FROM summary_exit WHERE exit_code >= -1"
        ).fetchone()[0]
        non_zero_row = conn.execute(
            "SELECT COALESCE(SUM(count),0) FROM summary_exit WHERE exit_code > 0"
        ).fetchone()[0]
        entropy_row = conn.execute(
            "SELECT COALESCE(SUM(count),0) FROM summary_ent WHERE entropy = 1"
        ).fetchone()[0]
        hosts_row = conn.execute("SELECT COUNT(*) FROM summary_hosts").fetchone()[0]
        sessions_row = conn.execute("SELECT COUNT(*) FROM summary_sessions").fetchone()[0]
        first_ts_row = conn.execute("SELECT MIN(hour) * 3600 FROM summary_ts").fetchone()[0]
        last_ts_row = max_ts

        conn.execute(
            "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('overview_total', ?)",
            (str(total_row),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('overview_with_exit', ?)",
            (str(with_exit_row),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('overview_failures', ?)",
            (str(non_zero_row),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('overview_entropy', ?)",
            (str(entropy_row),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('overview_hosts', ?)",
            (str(hosts_row),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('overview_sessions', ?)",
            (str(sessions_row),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('overview_first_ts', ?)",
            (str(first_ts_row if first_ts_row else 0.0),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO summary_meta (key, value) VALUES ('overview_last_ts', ?)",
            (str(last_ts_row),),
        )
        # Return total hour-rows in summary_ts as the write count
        hour_count = conn.execute('SELECT COUNT(*) FROM summary_ts').fetchone()[0]
        conn.commit()
        return hour_count


# ---------------------------------------------------------------------------
# Window helper
# ---------------------------------------------------------------------------


def _window_hours(since_days: int) -> tuple[int, int]:
    end = time.time()
    start = end - since_days * 86400
    return int(start // 3600), int(end // 3600)


# ---------------------------------------------------------------------------
# Summary-backed queries (same shapes as retrace/analytics.py)
# ---------------------------------------------------------------------------


def _meta_int(conn, key: str, default: int = 0) -> int:
    row = conn.execute("SELECT value FROM summary_meta WHERE key=?", (key,)).fetchone()
    return int(row[0]) if row else default


def _meta_float(conn, key: str, default: float = 0.0) -> float:
    row = conn.execute("SELECT value FROM summary_meta WHERE key=?", (key,)).fetchone()
    return float(row[0]) if row else default


def summary_overview(conn, since_days: int = 30) -> dict[str, Any]:
    """Global overview (no window on totals, matching analytics.overview)."""
    total = _meta_int(conn, "overview_total")
    if total == 0:
        total = conn.execute("SELECT COALESCE(SUM(count),0) FROM summary_ts").fetchone()[0]
    by_source = dict(
        conn.execute(
            "SELECT source, SUM(count) FROM summary_src WHERE source!='' "
            "GROUP BY source ORDER BY 2 DESC"
        ).fetchall()
    )
    by_shell = dict(
        conn.execute(
            "SELECT shell, SUM(count) FROM summary_shell WHERE shell!='' "
            "GROUP BY shell ORDER BY 2 DESC"
        ).fetchall()
    )
    failures = _meta_int(conn, "overview_failures")
    with_exit = _meta_int(conn, "overview_with_exit")
    entropy = _meta_int(conn, "overview_entropy")
    hosts = _meta_int(conn, "overview_hosts")
    sessions = _meta_int(conn, "overview_sessions")
    alerts_open = conn.execute("SELECT COUNT(*) FROM alerts WHERE acked=0").fetchone()[0]
    alerts_total = conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
    first_ts = _meta_float(conn, "overview_first_ts")
    last_ts = _meta_float(conn, "overview_last_ts")
    return {
        "total": total,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "hosts": hosts,
        "sessions": sessions,
        "alerts_open": alerts_open,
        "alerts_total": alerts_total,
        "failures": failures,
        "failure_rate": round(failures / with_exit * 100, 2) if with_exit else 0.0,
        "by_source": by_source,
        "by_shell": by_shell,
        "entropy_flagged": entropy,
    }


def summary_series(conn, bucket: str = "day", since_days: int = 30) -> list[dict[str, Any]]:
    h0, h1 = _window_hours(since_days)
    rows = conn.execute(
        "SELECT strftime('%Y-%m-%d', hour*3600, 'unixepoch') AS d, SUM(count) "
        "FROM summary_ts WHERE hour>=? AND hour<? GROUP BY d ORDER BY d",
        (h0, h1),
    ).fetchall()
    filled = _zero_fill("day", h0 * 3600, h1 * 3600)
    for d, n in rows:
        filled[d] = n
    alrts = conn.execute(
        "SELECT strftime('%Y-%m-%d', ts, 'unixepoch') AS d, COUNT(*) "
        "FROM alerts WHERE ts>=? AND ts<? GROUP BY d",
        (h0 * 3600, h1 * 3600),
    ).fetchall()
    a_filled = _zero_fill("day", h0 * 3600, h1 * 3600)
    for d, n in alrts:
        a_filled[d] = n
    return [
        {"bucket": k, "commands": filled.get(k, 0), "alerts": a_filled.get(k, 0)}
        for k in filled
    ]


def summary_hourly(conn, since_days: int = 30) -> list[dict[str, Any]]:
    h0, h1 = _window_hours(since_days)
    rows = conn.execute(
        "SELECT hour%24 AS h, SUM(count) FROM summary_ts "
        "WHERE hour>=? AND hour<? GROUP BY h",
        (h0, h1),
    ).fetchall()
    by_hour = dict(rows)
    return [{"hour": h, "count": by_hour.get(h, 0)} for h in range(24)]


def summary_weekday(conn, since_days: int = 90) -> list[dict[str, Any]]:
    h0, h1 = _window_hours(since_days)
    rows = conn.execute(
        "SELECT CAST(strftime('%w', hour*3600, 'unixepoch') AS INTEGER) AS d, SUM(count) "
        "FROM summary_ts WHERE hour>=? AND hour<? GROUP BY d",
        (h0, h1),
    ).fetchall()
    by_day = dict(rows)
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    return [{"day": names[d], "count": by_day.get(d, 0)} for d in range(7)]


def summary_usage(conn, limit: int = 25, since_days: int = 30) -> dict[str, Any]:
    h0, h1 = _window_hours(since_days)
    total = conn.execute(
        "SELECT COALESCE(SUM(count),0) FROM summary_usage WHERE hour>=? AND hour<? AND cmd_name!=''",
        (h0, h1),
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT cmd_name, SUM(count) AS n FROM summary_usage "
        "WHERE hour>=? AND hour<? AND cmd_name!='' GROUP BY cmd_name ORDER BY n DESC LIMIT ?",
        (h0, h1, limit),
    ).fetchall()
    items = [
        {"name": name, "count": n, "share": round(n / total * 100, 2) if total else 0.0}
        for name, n in rows
    ]
    return {"total": total, "items": items}


def summary_top_commands(conn, limit: int = 20, since_days: int = 30) -> list[dict[str, Any]]:
    cutoff_day = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT command, SUM(count) AS n FROM summary_cmd_day "
        "WHERE day>=? AND command!='' GROUP BY command ORDER BY n DESC LIMIT ?",
        (cutoff_day, limit),
    ).fetchall()
    return [{"command": c, "count": n} for c, n in rows]


def summary_dirs(conn, limit: int = 10, since_days: int = 30) -> list[dict[str, Any]]:
    h0, h1 = _window_hours(since_days)
    rows = conn.execute(
        "SELECT cwd, SUM(count) AS n FROM summary_dir "
        "WHERE hour>=? AND hour<? AND cwd!='' GROUP BY cwd ORDER BY n DESC LIMIT ?",
        (h0, h1, limit),
    ).fetchall()
    return [{"cwd": c, "count": n} for c, n in rows]


def summary_git(conn, limit: int = 10, since_days: int = 30) -> dict[str, Any]:
    h0, h1 = _window_hours(since_days)
    repos = conn.execute(
        "SELECT repo, branch, SUM(count) AS n FROM summary_git "
        "WHERE hour>=? AND hour<? AND repo!='' "
        "GROUP BY repo, branch ORDER BY n DESC LIMIT ?",
        (h0, h1, limit),
    ).fetchall()
    dirty = conn.execute(
        "SELECT COALESCE(SUM(count),0) FROM summary_git "
        "WHERE hour>=? AND hour<? AND dirty=1",
        (h0, h1),
    ).fetchone()[0]
    return {
        "repos": [{"repo": r, "branch": b, "count": n} for r, b, n in repos],
        "dirty_commands": dirty,
    }


def summary_failures(conn, since_days: int = 30) -> dict[str, Any]:
    h0, h1 = _window_hours(since_days)
    rows = conn.execute(
        "SELECT exit_code, SUM(count) AS n FROM summary_exit "
        "WHERE hour>=? AND hour<? GROUP BY exit_code ORDER BY n DESC",
        (h0, h1),
    ).fetchall()
    items = [{"exit_code": None if c == _EXIT_NULL else c, "count": n} for c, n in rows]
    total = sum(n for _, n in rows)
    non_zero = sum(n for c, n in rows if c > 0)
    return {
        "total_with_exit": total,
        "failures": non_zero,
        "failure_rate": round(non_zero / total * 100, 2) if total else 0.0,
        "by_code": items,
    }


def summary_durations(conn, since_days: int = 30) -> dict[str, Any]:
    h0, h1 = _window_hours(since_days)
    rows = conn.execute(
        "SELECT bucket, SUM(count) FROM summary_dur "
        "WHERE hour>=? AND hour<? GROUP BY bucket ORDER BY bucket",
        (h0, h1),
    ).fetchall()
    total = sum(n for _, n in rows)
    if total == 0:
        return {"count": 0, "avg_ms": 0, "p50_ms": 0, "p95_ms": 0, "p99_ms": 0, "max_ms": 0}

    def pct(p: float) -> int:
        target = p * total
        acc = 0
        for bucket, n in rows:
            acc += n
            if acc >= target:
                return bucket * _DUR_BUCKET_MS
        return rows[-1][0] * _DUR_BUCKET_MS

    avg = sum(bucket * _DUR_BUCKET_MS * n for bucket, n in rows) / total
    return {
        "count": total,
        "avg_ms": int(avg),
        "p50_ms": pct(0.50),
        "p95_ms": pct(0.95),
        "p99_ms": pct(0.99),
        "max_ms": rows[-1][0] * _DUR_BUCKET_MS,
    }


def summary_sessions(conn, since_days: int = 30) -> dict[str, Any]:
    from .analytics import session_stats

    return session_stats(conn, since_days=since_days)


def summary_entropy(conn, since_days: int = 30) -> dict[str, Any]:
    h0, h1 = _window_hours(since_days)
    n = conn.execute(
        "SELECT COALESCE(SUM(count),0) FROM summary_ent "
        "WHERE hour>=? AND hour<? AND entropy=1",
        (h0, h1),
    ).fetchone()[0]
    recent = conn.execute(
        "SELECT ts, command FROM commands "
        "WHERE ts>=? AND ts<? AND entropy=1 ORDER BY ts DESC LIMIT 10",
        (h0 * 3600, h1 * 3600),
    ).fetchall()
    return {"flagged": n, "recent": [{"ts": t, "command": c} for t, c in recent]}


def summary_alert_summary(conn, since_days: int = 30) -> dict[str, Any]:
    h0, h1 = _window_hours(since_days)
    by_rule = conn.execute(
        "SELECT rule, COUNT(*) FROM alerts WHERE ts>=? AND ts<? GROUP BY rule ORDER BY 2 DESC",
        (h0 * 3600, h1 * 3600),
    ).fetchall()
    by_severity = conn.execute(
        "SELECT severity, COUNT(*) FROM alerts WHERE ts>=? AND ts<? GROUP BY severity ORDER BY 2 DESC",
        (h0 * 3600, h1 * 3600),
    ).fetchall()
    return {
        "by_rule": [{"rule": r, "count": n} for r, n in by_rule],
        "by_severity": dict(by_severity),
    }


def summary_heatmap(conn, days: int = 30) -> dict[str, Any]:
    h0, h1 = _window_hours(days)
    rows = conn.execute(
        "SELECT strftime('%Y-%m-%d', hour*3600, 'unixepoch') AS d, hour%24 AS h, SUM(count) "
        "FROM summary_ts WHERE hour>=? AND hour<? GROUP BY d, h",
        (h0, h1),
    ).fetchall()
    return {"days": days, "cells": [{"date": d, "hour": h, "count": n} for d, h, n in rows]}


# ---------------------------------------------------------------------------
# Aggregated payloads (drop-in for analytics.full_report / dashboard)
# ---------------------------------------------------------------------------


def summary_dashboard(conn, days: int = 30) -> dict[str, Any]:
    return {
        "overview": summary_overview(conn, since_days=days),
        "series": summary_series(conn, bucket="day", since_days=days),
        "hourly": summary_hourly(conn, since_days=days),
        "weekday": summary_weekday(conn, since_days=days),
        "usage": summary_usage(conn, limit=25, since_days=days),
        "top_commands": summary_top_commands(conn, limit=20, since_days=days),
        "heatmap": summary_heatmap(conn, days=days),
    }


def summary_full_report(conn, since_days: int = 30) -> dict[str, Any]:
    """Everything the report generator needs — same shape as full_report()."""
    return {
        "generated_at": time.time(),
        "since_days": since_days,
        "overview": summary_overview(conn, since_days=since_days),
        "series": summary_series(conn, bucket="day", since_days=since_days),
        "top_commands": summary_top_commands(conn, limit=20, since_days=since_days),
        "usage": summary_usage(conn, limit=25, since_days=since_days),
        "dirs": summary_dirs(conn, limit=10, since_days=since_days),
        "git": summary_git(conn, limit=10, since_days=since_days),
        "failures": summary_failures(conn, since_days=since_days),
        "durations": summary_durations(conn, since_days=since_days),
        "sessions": summary_sessions(conn, since_days=since_days),
        "alerts": summary_alert_summary(conn, since_days=since_days),
        "hourly": summary_hourly(conn, since_days=since_days),
        "weekday": summary_weekday(conn, since_days=since_days),
        "heatmap": summary_heatmap(conn, days=since_days),
        "entropy": summary_entropy(conn, since_days=since_days),
    }