"""llama-token-monitor collector.

Streams `journalctl -u llama-swap -o short-iso`, parses it with
llama_log_parser, and writes token/cache/model metrics to SQLite.

Run: python3 collector.py [--once] [--backfill]
  --once      backfill + drain current journal, then exit (used by tests/cron)
  --backfill  force a backfill even when the DB already has data (full-journal
              re-collection; upserts + ts-dedupe keep it idempotent)

Design notes:
  * Only ONE llama-server process is alive at a time (llama-swap default),
    so model attribution from markers is unambiguous; task ids are only
    unique per process, hence the (model, process_start_ts, task) key.
  * Backfill on first start covers the ENTIRE journal by default
    (LTM_BACKFILL_HOURS=0); collected data is never deleted from the DB —
    it is the permanent store, so windows of any length (10..31 d, "all")
    can be queried later.
  * If the journalctl process dies (rotation, restart) we resume with
    --since <last seen ts>. Lines whose journal timestamp is <= last_ts are
    skipped at the collector, so any overlap (second-granular --since
    boundary, clock skew, re-reads after stall recovery) cannot produce
    duplicate rows.
  * Stall watchdog: if journalctl -f makes no progress for
    LTM_STALL_SEC (e.g. our wall clock ran behind the journal and
    --since points into the future), we abort the follow and resume from
    max(now - LTM_STALL_LOOKBACK_MIN, 0); the ts-based skip discards the
    re-read lines, so no data is double-counted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import deque
from pathlib import Path

from llama_log_parser import LlamaLogParser, _ts_ms

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

CONFIG = {
    "unit": os.environ.get("LTM_UNIT", "llama-swap"),
    "db_path": os.environ.get("LTM_DB", str(DATA_DIR / "monitor.db")),
    # 0 = the whole journal (all available history), not just a trailing window.
    "backfill_hours": float(os.environ.get("LTM_BACKFILL_HOURS", "0")),
    "flush_lines": int(os.environ.get("LTM_FLUSH_LINES", "2000")),
    "flush_sec": float(os.environ.get("LTM_FLUSH_SEC", "5")),
    "heartbeat_sec": float(os.environ.get("LTM_HEARTBEAT_SEC", "15")),
    "stall_sec": float(os.environ.get("LTM_STALL_SEC", "300")),
}

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY,
  model TEXT, process_start_ts INTEGER, task INTEGER,
  slot INTEGER, first_ts INTEGER, last_ts INTEGER, completed INTEGER,
  prompt_new_tokens INTEGER, prompt_total_est INTEGER,
  prompt_ms REAL, prompt_tps REAL, prompt_max_tps REAL, prompt_samples INTEGER,
  gen_tokens INTEGER, gen_ms REAL, gen_tps REAL, tg3s_last REAL,
  total_ms REAL, total_tokens INTEGER,
  cache_hit_ratio REAL,
  draft_acceptance REAL, draft_accepted INTEGER, draft_generated INTEGER,
  draft_mean_len REAL,
  graphs_reused INTEGER, truncated INTEGER, release_total_tokens INTEGER,
  UNIQUE (model, process_start_ts, task)
);
CREATE INDEX IF NOT EXISTS idx_tasks_first_ts ON tasks(first_ts);
CREATE INDEX IF NOT EXISTS idx_tasks_model ON tasks(model);
CREATE TABLE IF NOT EXISTS gen_samples (
  id INTEGER PRIMARY KEY,
  model TEXT, task INTEGER, slot INTEGER, ts INTEGER,
  n_gen INTEGER, tg REAL, tg3s REAL
);
CREATE INDEX IF NOT EXISTS idx_gen_ts ON gen_samples(ts);
CREATE TABLE IF NOT EXISTS model_events (
  id INTEGER PRIMARY KEY,
  model TEXT, ts INTEGER, kind TEXT, reason TEXT,
  n_slots INTEGER, n_ctx_slot INTEGER, file TEXT, args TEXT, env TEXT
);
CREATE INDEX IF NOT EXISTS idx_mev_ts ON model_events(ts);
CREATE TABLE IF NOT EXISTS cache_events (
  id INTEGER PRIMARY KEY,
  model TEXT, ts INTEGER, kind TEXT, size_mib REAL, limit_mib REAL
);
CREATE INDEX IF NOT EXISTS idx_cev_ts ON cache_events(ts);
CREATE TABLE IF NOT EXISTS swap_events (
  id INTEGER PRIMARY KEY,
  model TEXT, ts INTEGER, evicted TEXT
);
CREATE TABLE IF NOT EXISTS start_failures (
  id INTEGER PRIMARY KEY,
  model TEXT, ts INTEGER, reason TEXT
);
CREATE TABLE IF NOT EXISTS process_exits (
  id INTEGER PRIMARY KEY,
  model TEXT, ts INTEGER, code INTEGER, err TEXT
);
CREATE TABLE IF NOT EXISTS errors (
  id INTEGER PRIMARY KEY,
  model TEXT, ts INTEGER, task INTEGER, message TEXT
);
CREATE INDEX IF NOT EXISTS idx_err_ts ON errors(ts);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY, value TEXT
);
"""


def connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    return conn


def meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


class Collector:
    def __init__(self, conn: sqlite3.Connection, unit: str) -> None:
        self.conn = conn
        self.unit = unit
        self.parser = LlamaLogParser()
        self.dedupe: deque[str] = deque(maxlen=512)
        self.dedupe_set: set[str] = set()
        # Max journal ts fully consumed. Anything strictly older is a re-read
        # (journalctl --since is second-granular; stall recovery replays a
        # lookback window) and is dropped before parsing.
        self.last_ts = 0
        self.buf_lines = 0
        self.buf_tasks: dict[tuple, dict] = {}
        self.buf_gen: list[tuple] = []
        self.buf_model_events: list[tuple] = []
        self.buf_cache_events: list[tuple] = []
        self.buf_swap: list[tuple] = []
        self.buf_failures: list[tuple] = []
        self.buf_exits: list[tuple] = []
        self.buf_errors: list[tuple] = []
        self.started = time.time()

    # ------------------------------------------------------------- context
    def seed_context(self) -> None:
        """Pre-seed the parser's (model, process_start_ts) from the DB.

        After a collector restart the journal replay (from last_ts) does not
        re-deliver the 'Executing start command' line, so the parser would
        start with model=None and attribute every following launch_slot_ line
        to a NULL model. Since only one llama-server runs at a time, the most
        recent model_event tells us what is (or was) active. A 'stop' means
        nothing is loaded.
        """
        row = self.conn.execute(
            "SELECT model, ts, kind FROM model_events "
            "WHERE model IS NOT NULL ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        if not row:
            return
        model, ts, kind = row
        if kind in ("start", "loaded", "load_file", "load_mmproj", "init"):
            self.parser.reset(model, int(ts))
            print(f"[collector] seeded context model={model} pstart={ts}", flush=True)
        else:
            # last event was a stop/ttl unload: nothing active
            self.parser.model = None
            print(f"[collector] context empty (last event kind={kind})", flush=True)

    def heal_orphans(self) -> None:
        """Attribute NULL-model rows (pre-context, after restart) to the
        seeded context. Safe: one server at a time, task ids are per-process.
        """
        if not self.parser.model:
            return
        m, ps = self.parser.model, self.parser.process_start_ts
        have = {r[0] for r in self.conn.execute(
            "SELECT task FROM tasks WHERE model=? AND process_start_ts=?", (m, ps))}
        orphans = self.conn.execute(
            "SELECT task FROM tasks WHERE model IS NULL AND process_start_ts=0").fetchall()
        moved = 0
        with self.conn:
            for (t,) in orphans:
                if t in have:
                    self.conn.execute(
                        "DELETE FROM tasks WHERE model IS NULL AND process_start_ts=0 AND task=?", (t,))
                else:
                    self.conn.execute(
                        "UPDATE tasks SET model=?, process_start_ts=? "
                        "WHERE model IS NULL AND process_start_ts=0 AND task=?", (m, ps, t))
                    moved += 1
        if orphans:
            print(f"[collector] healed {len(orphans)} orphan tasks ({moved} re-attributed)", flush=True)

    # ------------------------------------------------------------- dedupe
    def _seen(self, line: str) -> bool:
        h = hashlib.blake2b(line.encode(), digest_size=12).digest()
        if h in self.dedupe_set:
            return True
        if len(self.dedupe) == self.dedupe.maxlen:
            self.dedupe_set.discard(self.dedupe[0])
        self.dedupe.append(h)
        self.dedupe_set.add(h)
        return False

    # ------------------------------------------------------------- parsing
    JLINE = re.compile(
        r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})([+-]\d{2}:\d{2})?\s"
    )

    @staticmethod
    def _line_ts_ms(line: str) -> int:
        """Epoch ms of a journal line's timestamp, 0 if it can't be parsed."""
        m = Collector.JLINE.match(line)
        if not m:
            return 0
        return _ts_ms(m.group(1), m.group(2) or "")

    def feed_lines(self, lines) -> None:
        fresh = []
        for l in lines:
            ts = self._line_ts_ms(l)
            if ts and self.last_ts and ts < self.last_ts:
                # strictly older than everything already consumed: re-read
                # after a resume (journalctl --since is second-granular, and
                # stall recovery replays a lookback window)
                continue
            if self._seen(l):
                # same-second overlap at the resume boundary
                continue
            fresh.append(l)
        if not fresh:
            return
        res = self.parser.feed(iter(fresh))
        self.last_ts = max(self.last_ts, res.max_ts)
        self._buffer_result(res)

    def _buffer_result(self, res) -> None:
        for t in res.tasks:
            key = (t.model, t.process_start_ts, t.task)
            self.buf_tasks[key] = t.to_row()
        for g in res.gen_samples:
            self.buf_gen.append((g["model"], g["task"], g["slot"], g["ts"],
                                 g["n_gen"], g["tg"], g["tg3s"]))
        for e in res.model_events:
            self.buf_model_events.append((
                e.get("model"), e["ts"], e["kind"], e.get("reason"),
                e.get("n_slots"), e.get("n_ctx_slot"), e.get("file"),
                json.dumps(e.get("args") or {}), e.get("env"),
            ))
        for c in res.cache_events:
            self.buf_cache_events.append((
                c.get("model"), c["ts"], c["kind"], c.get("size_mib"), c.get("limit_mib"),
            ))
        for s in res.swap_events:
            self.buf_swap.append((s["model"], s["ts"], json.dumps(s["evicted"])))
        for f in res.start_failures:
            self.buf_failures.append((f["model"], f["ts"], f["reason"]))
        for x in res.process_exits:
            self.buf_exits.append((x["model"], x["ts"], x["code"], x["err"]))
        for err in res.errors:
            self.buf_errors.append((err.get("model"), err["ts"], err["task"], err["message"]))
        self.buf_lines += res.lines

    # ------------------------------------------------------------- flush
    def flush(self) -> None:
        if not any([self.buf_tasks, self.buf_gen, self.buf_model_events,
                    self.buf_cache_events, self.buf_swap, self.buf_failures,
                    self.buf_exits, self.buf_errors]):
            return
        with self.conn:
            for key, row in self.buf_tasks.items():
                cols = ("model", "process_start_ts", "task", "slot", "first_ts", "last_ts",
                        "completed", "prompt_new_tokens", "prompt_total_est",
                        "prompt_ms", "prompt_tps", "prompt_max_tps", "prompt_samples",
                        "gen_tokens", "gen_ms", "gen_tps", "tg3s_last",
                        "total_ms", "total_tokens", "cache_hit_ratio",
                        "draft_acceptance", "draft_accepted", "draft_generated",
                        "draft_mean_len", "graphs_reused", "truncated", "release_total_tokens")
                vals = [row.get(c) for c in cols]
                sql = (f"INSERT INTO tasks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                       "ON CONFLICT(model, process_start_ts, task) DO UPDATE SET "
                       + ", ".join(f"{c}=excluded.{c}" for c in cols if c not in ("model", "process_start_ts", "task")))
                self.conn.execute(sql, vals)
            if self.buf_gen:
                self.conn.executemany(
                    "INSERT INTO gen_samples(model, task, slot, ts, n_gen, tg, tg3s) "
                    "VALUES(?,?,?,?,?,?,?)", self.buf_gen)
            if self.buf_model_events:
                self.conn.executemany(
                    "INSERT INTO model_events(model, ts, kind, reason, n_slots, n_ctx_slot, file, args, env) "
                    "VALUES(?,?,?,?,?,?,?,?,?)", self.buf_model_events)
            if self.buf_cache_events:
                self.conn.executemany(
                    "INSERT INTO cache_events(model, ts, kind, size_mib, limit_mib) "
                    "VALUES(?,?,?,?,?)", self.buf_cache_events)
            if self.buf_swap:
                self.conn.executemany(
                    "INSERT INTO swap_events(model, ts, evicted) VALUES(?,?,?)", self.buf_swap)
            if self.buf_failures:
                self.conn.executemany(
                    "INSERT INTO start_failures(model, ts, reason) VALUES(?,?,?)",
                    self.buf_failures)
            if self.buf_exits:
                self.conn.executemany(
                    "INSERT INTO process_exits(model, ts, code, err) VALUES(?,?,?,?)",
                    self.buf_exits)
            if self.buf_errors:
                self.conn.executemany(
                    "INSERT INTO errors(model, ts, task, message) VALUES(?,?,?,?)",
                    self.buf_errors)
            # last_ts is a cursor: only advance it, never regress (a parallel
            # full-journal backfill may flush with an older max in flight).
            if self.last_ts:
                prev = meta_get(self.conn, "last_ts")
                if prev is None or self.last_ts > int(prev):
                    meta_set(self.conn, "last_ts", str(self.last_ts))
            meta_set(self.conn, "collector_heartbeat", str(int(time.time() * 1000)))
        n_tasks, n_gen = len(self.buf_tasks), len(self.buf_gen)
        self.buf_tasks.clear(); self.buf_gen.clear()
        self.buf_model_events.clear(); self.buf_cache_events.clear()
        self.buf_swap.clear(); self.buf_failures.clear()
        self.buf_exits.clear(); self.buf_errors.clear()
        self.buf_lines = 0
        if n_tasks or n_gen:
            print(f"[collector] flushed tasks={n_tasks} gen_samples={n_gen} last_ts={self.last_ts}",
                  flush=True)

    # ------------------------------------------------------------- sourcing
    def _journal_max_ts(self) -> int:
        """Epoch ms of the newest entry for our unit, 0 if unavailable."""
        cmd = ["journalctl", "-u", self.unit, "-o", "short-iso", "-n", "1"]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return 0
        for line in reversed(out.splitlines()):
            ts = self._line_ts_ms(line)
            if ts:
                return ts
        return 0

    def backfill(self) -> None:
        hours = CONFIG["backfill_hours"]
        cmd = ["journalctl", "-u", self.unit, "-o", "short-iso"]
        if hours > 0:
            cmd += ["--since", f"{hours} hours ago"]
        else:
            # no --since: the whole journal (all available history)
            pass
        print(f"[collector] backfill: {' '.join(cmd)}"
              f"{'' if hours > 0 else '  (whole journal)'}", flush=True)
        with subprocess.Popen(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as p:
            assert p.stdout is not None
            for line in p.stdout:
                self.feed_lines([line])
                if self.buf_lines >= CONFIG["flush_lines"]:
                    self.flush()
        self.flush()
        self.dedupe_tables()

    def dedupe_tables(self) -> None:
        """Drop duplicate rows left by a full-journal re-backfill running
        alongside the live collector (both legitimately re-read the same
        history). Keeps the lowest id per natural key; tasks is already an
        upsert and needs nothing. Idempotent — safe to run repeatedly.
        """
        dup_keys = {
            "gen_samples": ("model", "task", "slot", "ts"),
            "model_events": ("model", "ts", "kind", "reason",
                             "n_slots", "n_ctx_slot", "file"),
            "cache_events": ("model", "ts", "kind", "size_mib", "limit_mib"),
            "swap_events": ("model", "ts", "evicted"),
            "start_failures": ("model", "ts", "reason"),
            "process_exits": ("model", "ts", "code", "err"),
            "errors": ("model", "ts", "task", "message"),
        }
        total = 0
        with self.conn:
            for table, keys in dup_keys.items():
                k = ", ".join(keys)
                removed = self.conn.execute(
                    f"DELETE FROM {table} WHERE id NOT IN "
                    f"(SELECT MIN(id) FROM {table} GROUP BY {k})"
                ).rowcount
                total += removed or 0
        if total:
            print(f"[collector] dedupe: removed {total} duplicate rows", flush=True)

    def follow(self, once: bool = False) -> None:
        while True:
            since = self.last_ts
            # If our cursor is ahead of the newest journal entry (clock skew,
            # or a stale/future last_ts), journalctl --since <future> would
            # stream nothing and block forever. Clamp to the journal's max so
            # we catch up from real data; feed_lines' ts-skip drops the replay.
            jmax = self._journal_max_ts()
            if since and jmax and since > jmax + 5_000:
                print(f"[collector] cursor {since} ahead of journal max {jmax}; "
                      f"re-anchoring", flush=True)
                since = jmax
            cmd = ["journalctl", "-u", self.unit, "-o", "short-iso"]
            if since:
                cmd += ["--since", time.strftime(
                    "%Y-%m-%dT%H:%M:%S", time.localtime(since / 1000))]
            else:
                cmd += ["-n", "500"]
            cmd += ["-f"] if not once else ["-n", "1000000"]
            print(f"[collector] follow: {' '.join(cmd)}", flush=True)
            last_flush = time.time()
            last_line = time.time()
            try:
                with subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, text=True) as p:
                    assert p.stdout is not None
                    for line in p.stdout:
                        last_line = time.time()
                        self.feed_lines([line])
                        now = time.time()
                        if (self.buf_lines >= CONFIG["flush_lines"]
                                or now - last_flush >= CONFIG["flush_sec"]):
                            self.flush()
                            last_flush = now
                    p.wait()
            except KeyboardInterrupt:
                self.flush()
                raise
            if once:
                self.flush()
                return
            # journalctl exited (rotation/stop). If it went quiet while our
            # cursor sat in the future, that is the stall case: the loop
            # re-runs the pre-check above and re-anchors before following.
            time.sleep(2)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="backfill + drain, then exit")
    ap.add_argument("--no-backfill", action="store_true")
    ap.add_argument("--backfill", action="store_true",
                    help="force a backfill even if the DB already has data")
    args = ap.parse_args()

    conn = connect(CONFIG["db_path"])
    col = Collector(conn, CONFIG["unit"])

    if not args.no_backfill:
        existing = int(meta_get(conn, "lines_processed") or 0)
        fresh = existing == 0 and meta_get(conn, "last_ts") is None
        if args.backfill or fresh:
            col.backfill()
        meta_set(conn, "lines_processed", str(existing + 1))

    col.seed_context()
    col.heal_orphans()
    # Resume the follow from the DB cursor, not from the tail of the journal:
    # without this a restart after downtime longer than ~500 journal lines
    # silently skipped everything in between (info lost, and never
    # re-collected — those lines age out of the journal). Skipped when a
    # backfill just ran: it already advanced last_ts past everything.
    if not col.last_ts:
        prev_ts = meta_get(conn, "last_ts")
        if prev_ts:
            col.last_ts = int(prev_ts)
            print(f"[collector] cursor from db last_ts={col.last_ts}", flush=True)
    col.follow(once=args.once)
    if args.backfill:
        # final pass: the live collector may have flushed the last
        # overlapping seconds after our journal snapshot finished
        col.dedupe_tables()


if __name__ == "__main__":
    main()
