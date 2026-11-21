"""SQLite storage for the Strata source (additive to the monitor DB).

All tables are created with `IF NOT EXISTS` and columns are added with
`ALTER TABLE ... ADD COLUMN` only when missing, so opening an existing monitor
database never rewrites or drops llama-swap data.

Times are epoch **seconds** (floats) here, mirroring `events.jsonl`; the API
converts to milliseconds on the way out because the dashboard works in ms.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from strata_core import idle_windows, merge_intervals, slot_occupancy

SCHEMA = """
-- `meta` is normally created by collector.py; the Strata collector can also
-- run standalone against a fresh database, so it creates the same key/value
-- table itself (idempotent, shared with the llama-swap side).
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY, value TEXT
);
CREATE TABLE IF NOT EXISTS strata_requests (
  request_id TEXT PRIMARY KEY,
  instance_id TEXT,
  seq INTEGER,
  started_at REAL,
  start_event TEXT,
  first_token_at REAL,
  finished_at REAL,
  duration_s REAL,
  prompt_tokens INTEGER,
  reused_tokens INTEGER,
  gen_tokens INTEGER,
  prompt_ms REAL,
  decode_ms REAL,
  decode_tok_s REAL,
  prefill_tok_s REAL,
  hit_rate REAL,
  outcome TEXT,
  complete INTEGER DEFAULT 0,
  tokens_at REAL,
  updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_strata_req_started ON strata_requests(started_at);
CREATE INDEX IF NOT EXISTS idx_strata_req_finished ON strata_requests(finished_at);
CREATE INDEX IF NOT EXISTS idx_strata_req_instance ON strata_requests(instance_id);

CREATE TABLE IF NOT EXISTS strata_instances (
  instance_id TEXT PRIMARY KEY,
  first_seq INTEGER,
  last_seq INTEGER,
  first_at REAL,
  last_at REAL,
  seen_at REAL,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS strata_gaps (
  id INTEGER PRIMARY KEY,
  instance_id TEXT,
  from_seq INTEGER,
  to_seq INTEGER,
  start_at REAL,
  end_at REAL,
  seen_at REAL,
  UNIQUE (instance_id, from_seq, to_seq)
);

-- Materialised view of the idle/nodata windows, refreshed by the collector for
-- long windows. The API computes its own windows from strata_requests (see
-- strata_store.idle_windows_for) so a custom threshold is always exact; this
-- table is the cheap pre-computed answer at the default threshold.
CREATE TABLE IF NOT EXISTS strata_idle (
  id INTEGER PRIMARY KEY,
  from_ts REAL,
  to_ts REAL,
  seconds REAL,
  kind TEXT,
  min_seconds REAL,
  computed_at REAL
);

CREATE TABLE IF NOT EXISTS strata_metrics (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  ts REAL,
  payload TEXT
);
"""

# Additive columns for databases created by an older build.
_EXTRA_COLUMNS = {
    "strata_requests": {
        "hit_rate": "REAL", "tokens_at": "REAL", "updated_at": "REAL",
        "start_event": "TEXT", "prompt_ms": "REAL", "decode_ms": "REAL",
        "prefill_tok_s": "REAL", "decode_tok_s": "REAL", "complete": "INTEGER DEFAULT 0",
    },
    "strata_instances": {"seen_at": "REAL", "updated_at": "REAL"},
    "strata_gaps": {"seen_at": "REAL"},
}


def connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    for table, cols in _EXTRA_COLUMNS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.commit()


# --------------------------------------------------------------- meta keys
def meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


# ------------------------------------------------------------------ writes
REQUEST_COLUMNS = (
    "request_id", "instance_id", "seq", "started_at", "start_event",
    "first_token_at", "finished_at", "duration_s", "prompt_tokens",
    "reused_tokens", "gen_tokens", "prompt_ms", "decode_ms", "decode_tok_s",
    "prefill_tok_s", "hit_rate", "outcome", "complete", "tokens_at", "updated_at",
)


def upsert_request(conn: sqlite3.Connection, row: dict) -> None:
    """Insert a request, keeping whatever richer data is already stored.

    Timings come from events, tokens from /metrics; either source may arrive
    first and either may be missing, so the two write paths fill their own
    columns and never blank the other's.
    """
    cols = [c for c in REQUEST_COLUMNS if row.get(c) is not None]
    sql = (f"INSERT INTO strata_requests ({', '.join(cols)}) "
           f"VALUES ({', '.join('?' * len(cols))}) "
           "ON CONFLICT(request_id) DO UPDATE SET "
           + ", ".join(f"{c}=COALESCE(excluded.{c}, strata_requests.{c})"
                       for c in cols if c != "request_id"))
    conn.execute(sql, [row[c] for c in cols])


TOKEN_COLUMNS = (
    "prompt_tokens", "reused_tokens", "gen_tokens", "prompt_ms", "decode_ms",
    "decode_tok_s", "prefill_tok_s", "hit_rate", "tokens_at",
)


def update_request_tokens(conn: sqlite3.Connection, request_id: str, row: dict) -> int:
    """Fill token columns of an existing request; returns rows touched.

    Timings come from events and tokens from /metrics: this path must never
    overwrite `started_at`/`finished_at` derived from the event log (the
    /metrics `time` is the end of the request and `duration_s` includes
    queueing, so it is a coarser estimate).
    """
    cols = [c for c in TOKEN_COLUMNS if row.get(c) is not None]
    if not cols:
        return 0
    cur = conn.execute(
        f"UPDATE strata_requests SET {', '.join(f'{c}=?' for c in cols)} "
        "WHERE request_id=?",
        [row[c] for c in cols] + [request_id],
    )
    return cur.rowcount or 0


def upsert_instance(conn: sqlite3.Connection, rec: dict) -> None:
    now = time.time()
    conn.execute(
        "INSERT INTO strata_instances(instance_id, first_seq, last_seq, first_at, last_at, seen_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(instance_id) DO UPDATE SET "
        "first_seq=MIN(strata_instances.first_seq, excluded.first_seq), "
        "last_seq=MAX(strata_instances.last_seq, excluded.last_seq), "
        "first_at=MIN(strata_instances.first_at, excluded.first_at), "
        "last_at=MAX(strata_instances.last_at, excluded.last_at), "
        "updated_at=excluded.updated_at",
        (rec.get("instance_id"), rec.get("first_seq"), rec.get("last_seq"),
         rec.get("first_at"), rec.get("last_at"), now, now),
    )


def insert_gap(conn: sqlite3.Connection, gap: dict) -> tuple[int | None, bool]:
    """Insert a gap record. Returns (row id, whether it was new)."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO strata_gaps(instance_id, from_seq, to_seq, start_at, end_at, seen_at) "
        "VALUES(?,?,?,?,?,?)",
        (gap.get("instance_id"), gap.get("from_seq"), gap.get("to_seq"),
         gap.get("start_at"), gap.get("end_at"), time.time()),
    )
    if cur.rowcount:
        return cur.lastrowid, True
    row = conn.execute(
        "SELECT id FROM strata_gaps WHERE instance_id IS ? AND from_seq IS ? AND to_seq IS ?",
        (gap.get("instance_id"), gap.get("from_seq"), gap.get("to_seq")),
    ).fetchone()
    return (row[0] if row else None), False


def close_gap(conn: sqlite3.Connection, gap_id: int, end_at: float) -> None:
    conn.execute("UPDATE strata_gaps SET end_at=? WHERE id=? AND end_at IS NULL",
                 (end_at, gap_id))


def save_metrics(conn: sqlite3.Connection, payload: dict) -> None:
    conn.execute(
        "INSERT INTO strata_metrics(id, ts, payload) VALUES(1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET ts=excluded.ts, payload=excluded.payload",
        (time.time(), json.dumps(payload, separators=(",", ":"))),
    )


# ------------------------------------------------------------------- reads
def window_requests(conn: sqlite3.Connection, since: float, until: float) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM strata_requests "
        "WHERE started_at IS NOT NULL AND finished_at IS NOT NULL "
        "AND finished_at >= ? AND started_at <= ? ORDER BY started_at",
        (since, until),
    ).fetchall()
    return [dict(r) for r in rows]


def all_intervals(conn: sqlite3.Connection) -> list[tuple[float, float]]:
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT started_at, finished_at FROM strata_requests "
        "WHERE started_at IS NOT NULL AND finished_at IS NOT NULL AND finished_at > started_at")]


def gap_rows(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT id, instance_id, from_seq, to_seq, start_at, end_at FROM strata_gaps "
        "ORDER BY id")]


def instances(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM strata_instances ORDER BY first_at")]


def coverage(conn: sqlite3.Connection) -> tuple[float | None, float | None, int]:
    """First/last request start and the total number of stored requests."""
    row = conn.execute(
        "SELECT MIN(started_at), MAX(finished_at), COUNT(*) FROM strata_requests "
        "WHERE started_at IS NOT NULL AND finished_at IS NOT NULL").fetchone()
    return row[0], row[1], row[2] or 0


def gap_spans(gaps, since: float, until: float) -> tuple[list[tuple[float, float]], bool]:
    """Gap records as time spans, clipped to the window.

    A gap with `start_at` NULL means the log began mid-stream (the very first
    records were never delivered): everything before `end_at` is unknown, so
    it is reported open-ended towards the past (`open_start=True`).
    """
    spans: list[tuple[float, float]] = []
    open_start = False
    for g in gaps:
        a = g.get("start_at")
        b = g.get("end_at")
        if a is None:
            a = since
            # only a gap that actually reaches into this window makes it
            # incomplete — an old open-ended gap entirely before it does not
            if b is None or b > since:
                open_start = True
        if b is None:
            b = until
        a, b = max(a, since), min(b, until)
        if b > a:
            spans.append((a, b))
    return merge_intervals(spans), open_start


def idle_windows_for(conn: sqlite3.Connection, since: float, until: float,
                     min_seconds: float = 60.0) -> dict:
    """Idle + no-data windows for [since, until], computed from the request log."""
    intervals = all_intervals(conn)
    gaps = gap_rows(conn)
    nodata, open_start = gap_spans(gaps, since, until)
    data_from, data_to, n = coverage(conn)
    # when the log starts mid-stream the opening gap (`start_at` NULL) is
    # clipped to the window start above, so [since, first event) is reported
    # as "no data" instead of a fake idle stretch
    windows = idle_windows(intervals, since, until, min_seconds=min_seconds, nodata=nodata)
    return {
        "since": since,
        "until": until,
        "min_seconds": min_seconds,
        "windows": windows,
        "nodata_spans": [{"from": a, "to": b} for a, b in nodata],
        "open_start": open_start,
        "requests": n,
        "coverage_from": data_from,
        "coverage_to": data_to,
    }


def occupancy_for(conn: sqlite3.Connection, since: float, until: float) -> dict:
    return slot_occupancy(all_intervals(conn), since, until)


# ------------------------------------------------------- idle cache refresh
def refresh_idle_cache(conn: sqlite3.Connection, min_seconds: float = 5.0) -> list[dict]:
    """Recompute the materialised idle table over all stored history."""
    data_from, _, _ = coverage(conn)
    if data_from is None:
        conn.execute("DELETE FROM strata_idle")
        return []
    until = time.time()
    gaps = gap_rows(conn)
    nodata, _ = gap_spans(gaps, data_from, until)
    windows = idle_windows(all_intervals(conn), data_from, until,
                           min_seconds=min_seconds, nodata=nodata)
    conn.execute("DELETE FROM strata_idle")
    conn.executemany(
        "INSERT INTO strata_idle(from_ts, to_ts, seconds, kind, min_seconds, computed_at) "
        "VALUES(?,?,?,?,?,?)",
        [(w["from"], w["to"], w["seconds"], w["kind"], min_seconds, until) for w in windows],
    )
    return windows


def cached_idle(conn: sqlite3.Connection, since: float, until: float,
                min_seconds: float) -> list[dict]:
    """Idle windows from the materialised table, clipped to the window."""
    rows = conn.execute(
        "SELECT from_ts, to_ts, seconds, kind FROM strata_idle "
        "WHERE to_ts >= ? AND from_ts <= ? AND seconds >= ? ORDER BY from_ts",
        (since, until, min_seconds),
    ).fetchall()
    out = []
    for r in rows:
        a, b = max(r["from_ts"], since), min(r["to_ts"], until)
        if b <= a:
            continue
        out.append({"from": a, "to": b, "seconds": round(b - a, 3), "kind": r["kind"]})
    return out


def metrics_snapshot(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT ts, payload FROM strata_metrics WHERE id=1").fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row[1])
    except (TypeError, ValueError):
        return None
    return {"ts": row[0], "payload": payload}


__all__ = [
    "SCHEMA", "connect", "ensure_schema", "meta_get", "meta_set",
    "upsert_request", "update_request_tokens", "upsert_instance", "insert_gap",
    "close_gap", "save_metrics", "window_requests", "all_intervals", "gap_rows",
    "instances", "coverage", "gap_spans", "idle_windows_for",
    "occupancy_for", "refresh_idle_cache", "cached_idle", "metrics_snapshot",
]
