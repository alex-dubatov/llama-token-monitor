"""Strata source collector: tails events.jsonl, polls /metrics, writes SQLite.

Two inputs, two jobs:

* `events.jsonl` (written by the `strata-events` user service) — the only
  source of exact intervals. Tailed by byte offset + inode, both persisted in
  the monitor DB, so a collector restart neither re-reads nor skips data and a
  rotated file is reopened from the start.
* `GET /metrics` — polled every couple of seconds for live state, cumulative
  totals and per-request token counts. The 12 most recent requests in that
  payload are joined to the event-derived rows by `request_id`; only token
  columns are written, so the precise event timings are never overwritten.

If Strata is down the collector keeps retrying, records `source unavailable`
in `meta`, and writes **no** empty request rows: absence of data must not look
like a gap in the workload.

Engine logs under `~/.local/state/strata/launch/*.engine.log` are read only
for the token cross-check (`engine_log_totals`) — the lines carry no
timestamps, so they can never be used for timing.

Run standalone:   python3 strata_collector.py [--once]
Embedded mode is started by collector.py (see start_strata_thread).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

import httpx

import strata_store as store
from strata_core import DEFAULT_REQUEST_TIMEOUT_S, EventAggregator

HOME = Path.home()

CONFIG = {
    "db_path": os.environ.get("LTM_DB", str(Path(__file__).resolve().parent.parent / "data" / "monitor.db")),
    "events_path": os.environ.get("LTM_STRATA_EVENTS", str(HOME / ".local/state/strata/events.jsonl")),
    "metrics_url": os.environ.get("LTM_STRATA_URL", "http://127.0.0.1:8082/metrics"),
    "poll_sec": float(os.environ.get("LTM_STRATA_POLL_SEC", "2")),
    "flush_sec": float(os.environ.get("LTM_STRATA_FLUSH_SEC", "5")),
    "heartbeat_sec": float(os.environ.get("LTM_STRATA_HEARTBEAT_SEC", "15")),
    "request_timeout_s": float(os.environ.get("LTM_STRATA_REQ_TIMEOUT", str(DEFAULT_REQUEST_TIMEOUT_S))),
    "idle_min_s": float(os.environ.get("LTM_STRATA_IDLE_MIN", "60")),
    "idle_floor_s": float(os.environ.get("LTM_STRATA_IDLE_FLOOR", "5")),
    "warmup_bytes": int(os.environ.get("LTM_STRATA_WARMUP_BYTES", "262144")),
    "metrics_timeout_s": float(os.environ.get("LTM_STRATA_METRICS_TIMEOUT", "3")),
}

ENGINE_LOG_GLOB = os.environ.get(
    "LTM_STRATA_ENGINE_LOGS", str(HOME / ".local/state/strata/launch/*.engine.log"))

ENGINE_LINE = re.compile(
    r"prompt (\d+) tokens = (\d+) reused \+ (\d+) read in ([\d.]+) ms .*?, "
    r"(\d+) generated in ([\d.]+) ms .*?drafts accepted (\d+) of (\d+)")


# --------------------------------------------------------------- event tail
class EventTail:
    """Byte-offset tailer that survives restarts and log rotation.

    The cursor (device, inode, offset) is persisted by the collector after
    every read. A partial trailing line is never consumed: the offset stops at
    the last newline, and the leftover bytes are prepended to the next read —
    otherwise half a JSON object would be lost or double-parsed.
    """

    def __init__(self, path: str, cursor: dict | None = None) -> None:
        self.path = Path(path).expanduser()
        cursor = cursor or {}
        self.dev = cursor.get("dev")
        self.ino = cursor.get("ino")
        self.offset = int(cursor.get("offset") or 0)
        self.rotated = False

    def cursor(self) -> dict:
        return {"dev": self.dev, "ino": self.ino, "offset": self.offset}

    def read_lines(self) -> list[str]:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return []
        if self.ino is not None and (st.st_ino, st.st_dev) != (self.ino, self.dev):
            # rotation / replacement: the new file starts at 0. The old file's
            # remaining bytes are unreachable, which the next seq jump or an
            # explicit gap record will report as missing data.
            self.offset = 0
            self.rotated = True
        if self.offset > st.st_size:
            self.offset = 0
        self.dev, self.ino = st.st_dev, st.st_ino
        try:
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return []
        # The offset only ever moves past a newline: a half-written line is
        # re-read from disk on the next call instead of being buffered here,
        # which cannot duplicate or drop bytes.
        last_nl = data.rfind(b"\n")
        if last_nl < 0:
            return []
        self.offset += last_nl + 1
        chunk = data[:last_nl]
        return [p.decode("utf-8", "replace") for p in chunk.split(b"\n") if p.strip()]


# ------------------------------------------------------------ token join
def _metrics_request_row(req: dict, now: float) -> dict:
    """Token-side view of one /metrics request entry."""
    prompt_tokens = req.get("prompt_tokens")
    reused = req.get("reused")
    prompt_read = req.get("prompt_read")
    if prompt_read is None and prompt_tokens is not None and reused is not None:
        prompt_read = max(prompt_tokens - reused, 0)
    prompt_ms = req.get("prompt_ms")
    prefill = None
    if prompt_read and prompt_ms:
        prefill = round(prompt_read / (prompt_ms / 1000.0), 2)
    end = req.get("time")
    duration = req.get("duration_s")
    started = None
    if end is not None and duration is not None:
        started = end - duration
    return {
        "request_id": req.get("id"),
        "prompt_tokens": prompt_tokens,
        "reused_tokens": reused,
        "gen_tokens": req.get("output_tokens"),
        "prompt_ms": prompt_ms,
        "decode_ms": req.get("decode_ms"),
        "decode_tok_s": req.get("decode_tok_s"),
        "prefill_tok_s": prefill,
        "hit_rate": req.get("hit_rate"),
        "tokens_at": now,
        # only used when the request has no event-derived row at all
        "started_at": started,
        "finished_at": end,
        "duration_s": duration,
        "outcome": req.get("finish"),
        "complete": 0,
    }


# --------------------------------------------------------------- collector
class StrataCollector:
    def __init__(self, db_path: str | None = None, events_path: str | None = None,
                 metrics_url: str | None = None, *, poll_sec: float | None = None,
                 flush_sec: float | None = None, idle_min_s: float | None = None,
                 idle_floor_s: float | None = None,
                 request_timeout_s: float | None = None,
                 warmup_bytes: int | None = None, clock=time.time) -> None:
        self.db_path = db_path or CONFIG["db_path"]
        self.events_path = events_path or CONFIG["events_path"]
        self.metrics_url = metrics_url or CONFIG["metrics_url"]
        self.poll_sec = CONFIG["poll_sec"] if poll_sec is None else poll_sec
        self.flush_sec = CONFIG["flush_sec"] if flush_sec is None else flush_sec
        self.idle_min_s = CONFIG["idle_min_s"] if idle_min_s is None else idle_min_s
        self.idle_floor_s = CONFIG["idle_floor_s"] if idle_floor_s is None else idle_floor_s
        self.warmup_bytes = CONFIG["warmup_bytes"] if warmup_bytes is None else warmup_bytes
        self.clock = clock
        self.conn: sqlite3.Connection = store.connect(self.db_path)
        self.agg = EventAggregator(
            request_timeout_s=CONFIG["request_timeout_s"]
            if request_timeout_s is None else request_timeout_s)
        self.tail: EventTail | None = None
        self.stop = False
        self._last_poll = 0.0
        self._last_flush = 0.0
        self._last_heartbeat = 0.0
        self.dirty = False
        self._gap_ids: dict[int, int] = {}     # aggregator gap key -> DB row id
        self.stats = {
            "lines": 0, "requests": 0, "gaps": 0, "dropped": 0,
            "metrics_ok": 0, "metrics_fail": 0, "last_error": None,
            "last_metrics_ts": None, "last_event_ts": None,
        }

    # ------------------------------------------------------------- open
    def open(self) -> sqlite3.Connection:
        """Connect + rebuild in-flight state on first use (and after a reopen)."""
        if self.tail is None:
            self.conn = store.connect(self.db_path)
            self.tail = EventTail(self.events_path, self._load_cursor())
            self._warmup()
        return self.conn

    def _load_cursor(self) -> dict:
        raw = store.meta_get(self.conn, "strata_cursor")
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            return {}

    def _save_cursor(self) -> None:
        if self.tail is None:
            return
        cur = self.tail.cursor()
        store.meta_set(self.conn, "strata_cursor", json.dumps(cur))

    def _warmup(self) -> None:
        """Replay the tail of the file to rebuild in-flight request state.

        Without this, a collector restarted mid-request would see the
        `finished` line for a request whose `admitted` it never read and drop
        it as an orphan. The replay is idempotent: completed requests are
        upserted with the same values, gaps are INSERT OR IGNORE, instance
        spans merge by min/max.
        """
        try:
            st = os.stat(self.events_path)
        except FileNotFoundError:
            return
        start = max(0, st.st_size - self.warmup_bytes)
        try:
            with open(self.events_path, "rb") as f:
                f.seek(start)
                data = f.read()
        except OSError:
            return
        lines = data.split(b"\n")
        if start > 0:
            lines = lines[1:]        # drop a possibly-truncated first line
        for raw in lines:
            line = raw.decode("utf-8", "replace")
            if line.strip():
                self.agg.feed_line(line)
        self.agg.close_open_gaps()
        self._persist(self.agg.drain(), count=False)
        self.conn.commit()
        n_open = len(self.agg.open)
        if n_open or self.stats["requests"]:
            print(f"[strata] warmup: open_requests={n_open} "
                  f"replayed={len(lines)} lines", flush=True)

    # ------------------------------------------------------------ reading
    def _read_events(self) -> None:
        if self.tail is None:
            return
        lines = self.tail.read_lines()
        if not lines:
            return
        for line in lines:
            self.agg.feed_line(line)
        self.stats["lines"] += len(lines)
        now = self.clock()
        for rid in self.agg.expire(now):
            self.stats["dropped"] += 1
            print(f"[strata] dropped incomplete request {rid} "
                  f"(no finished event within timeout)", flush=True)
        with self.conn:
            self._save_cursor()
            touched = self.agg.drain()
            if touched["instances"]:
                last_at = max((i["last_at"] for i in touched["instances"]), default=None)
                if last_at:
                    self.stats["last_event_ts"] = last_at
            self._persist(touched)
        self.dirty = True

    def _persist(self, effects: dict, count: bool = True) -> None:
        """Apply drained aggregator effects inside the caller's transaction.

        `count=False` is used by the warmup replay: it re-applies records that
        are already in the DB (idempotent) and must not inflate the counters.
        """
        conn = self.conn
        for rec in effects["instances"]:
            store.upsert_instance(conn, rec)
        for gap in effects["gaps"]:
            gap_id, inserted = store.insert_gap(conn, gap)
            if gap_id is not None:
                self._gap_ids[gap["gap_key"]] = gap_id
                if inserted and count:
                    self.stats["gaps"] += 1
        for close in effects["gap_closes"]:
            gap_id = self._gap_ids.get(close["gap_key"])
            if gap_id is not None:
                store.close_gap(conn, gap_id, close["end_at"])
        for req in effects["completed"]:
            req = dict(req)
            req.setdefault("updated_at", self.clock())
            store.upsert_request(conn, req)
            if count:
                self.stats["requests"] += 1

    # ------------------------------------------------------------ metrics
    def poll_metrics(self) -> dict | None:
        """Fetch /metrics; on failure record why and keep the previous data."""
        try:
            r = httpx.get(self.metrics_url, timeout=CONFIG["metrics_timeout_s"])
            r.raise_for_status()
            payload = r.json()
            if not isinstance(payload, dict):
                raise ValueError("metrics payload is not an object")
        except Exception as exc:  # noqa: BLE001 - Strata may simply be down
            self.stats["metrics_fail"] += 1
            self.stats["last_error"] = f"source unavailable: {exc.__class__.__name__}: {exc}"
            return None
        self.stats["metrics_ok"] += 1
        self.stats["last_error"] = None
        self.stats["last_metrics_ts"] = self.clock()
        return payload

    def _store_metrics(self, payload: dict) -> None:
        conn = self.conn
        now = self.clock()
        store.save_metrics(conn, _trim_payload(payload))
        for req in payload.get("requests") or []:
            if not isinstance(req, dict) or not req.get("id"):
                continue
            row = _metrics_request_row(req, now)
            rid = row["request_id"]
            # Event-derived row wins on timings; this path only fills tokens.
            if store.update_request_tokens(conn, rid, row) == 0:
                store.upsert_request(conn, row)

    # ------------------------------------------------------------- flush
    def flush(self) -> None:
        if self.conn is None:
            return
        with self.conn:
            pending = getattr(self, "_pending_metrics", None)
            if pending is not None:
                self._store_metrics(pending)
                self._pending_metrics = None
            self._save_cursor()
            self._write_status()
        if self.dirty:
            with self.conn:
                store.refresh_idle_cache(self.conn, min_seconds=self.idle_floor_s)
            self.dirty = False
        self._last_flush = self.clock()

    def _write_status(self) -> None:
        now = self.clock()
        status = {
            "available": self.stats["last_error"] is None,
            "last_error": self.stats["last_error"],
            "last_metrics_ts": self.stats["last_metrics_ts"],
            "last_event_ts": self.stats["last_event_ts"],
            "open_requests": len(self.agg.open),
            "lines": self.stats["lines"],
            "requests": self.stats["requests"],
            "gaps": self.stats["gaps"],
            "dropped": self.stats["dropped"],
            "metrics_ok": self.stats["metrics_ok"],
            "metrics_fail": self.stats["metrics_fail"],
            "events_path": self.events_path,
            "cursor": self.tail.cursor() if self.tail else None,
            "idle_min_s": self.idle_min_s,
        }
        store.meta_set(self.conn, "strata_status", json.dumps(status))
        store.meta_set(self.conn, "strata_heartbeat", str(int(now * 1000)))

    def _heartbeat(self) -> None:
        now = self.clock()
        if now - self._last_heartbeat < CONFIG["heartbeat_sec"]:
            return
        with self.conn:
            self._write_status()
        self._last_heartbeat = now

    # ---------------------------------------------------------------- tick
    def tick(self) -> None:
        self.open()
        self._read_events()
        now = self.clock()
        if now - self._last_poll >= self.poll_sec:
            payload = self.poll_metrics()
            if payload is not None:
                self._pending_metrics = payload
            self._last_poll = now
        if (self.dirty or getattr(self, "_pending_metrics", None) is not None) \
                and now - self._last_flush >= self.flush_sec:
            self.flush()
        self._heartbeat()

    def once(self) -> dict:
        """Single pass: read everything appended, poll once, flush."""
        self.open()
        self._read_events()
        payload = self.poll_metrics()
        if payload is not None:
            self._pending_metrics = payload
        self.flush()
        return dict(self.stats)

    # ---------------------------------------------------------------- loop
    def run(self) -> None:
        """Blocking loop; never raises out — Strata being down is normal."""
        retry_delay = 1.0
        while not self.stop:
            try:
                self.open()
                self.tick()
                retry_delay = 1.0
            except Exception as exc:  # noqa: BLE001 - the collector must survive
                print(f"[strata] collector error: {exc!r}; retrying in "
                      f"{retry_delay:.0f}s", flush=True)
                self.stats["last_error"] = f"collector error: {exc!r}"
                self.tail = None           # reopen the DB on the next tick
                time.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 30.0)
                continue
            time.sleep(0.5)

    def close(self) -> None:
        self.stop = True
        try:
            self.flush()
        except Exception:  # noqa: BLE001 - closing must not mask a real error
            pass
        finally:
            self.conn.close()

    # ------------------------------------------------------------- status
    def status(self) -> dict:
        conn = self.open()
        return {
            "heartbeat_ms": store.meta_get(conn, "strata_heartbeat"),
            "status": json.loads(store.meta_get(conn, "strata_status") or "{}"),
            "stats": dict(self.stats),
        }


# --------------------------------------------------------------- helpers
def _trim_payload(payload: dict) -> dict:
    """Keep the stored /metrics snapshot compact: the history series are for
    live display only and the API can always ask Strata for a fresh copy."""
    p = dict(payload)
    hist = p.get("history")
    if isinstance(hist, dict):
        p["history"] = {k: (v[-120:] if isinstance(v, list) else v)
                        for k, v in hist.items()}
    reqs = p.get("requests")
    if isinstance(reqs, list):
        p["requests"] = reqs[:12]
    return p


_ENGINE_CACHE: dict = {"key": None, "at": 0.0, "data": None}


def engine_log_totals(pattern: str | None = None, ttl: float = 120.0,
                      now: float | None = None) -> dict:
    """Cumulative token counts from the engine logs — cross-check only.

    The lines have no timestamps, so they cannot be attributed to a time; they
    are used to verify that the collected request-level tokens add up to what
    the engine itself reported over its lifetime.
    """
    now = time.time() if now is None else now
    pattern = pattern or ENGINE_LOG_GLOB
    if _ENGINE_CACHE["data"] is not None and _ENGINE_CACHE["key"] == pattern \
            and 0 <= now - _ENGINE_CACHE["at"] < ttl:
        return _ENGINE_CACHE["data"]
    data = {"requests": 0, "prompt_tokens": 0, "reused_tokens": 0,
            "generated": 0, "files": 0, "error": None}
    try:
        files = sorted(glob.glob(os.path.expanduser(pattern)))
        data["files"] = len(files)
        for path in files:
            with open(path, "r", errors="replace") as f:
                for line in f:
                    if "strata serve: prompt" not in line:
                        continue
                    m = ENGINE_LINE.search(line)
                    if not m:
                        continue
                    data["requests"] += 1
                    data["prompt_tokens"] += int(m.group(1))
                    data["reused_tokens"] += int(m.group(2))
                    data["generated"] += int(m.group(5))
    except OSError as exc:
        data["error"] = str(exc)
    _ENGINE_CACHE.update(key=pattern, at=now, data=data)
    return data


def start_strata_thread(db_path: str | None = None) -> "threading.Thread | None":
    """Start the Strata collector in a daemon thread (used by collector.py)."""
    if os.environ.get("LTM_STRATA", "1") == "0":
        print("[strata] disabled (LTM_STRATA=0)", flush=True)
        return None
    col = StrataCollector(db_path=db_path)

    def _run() -> None:
        try:
            col.run()
        except BaseException as exc:  # noqa: BLE001 - never kill the collector
            print(f"[strata] thread died: {exc!r}", flush=True)

    t = threading.Thread(target=_run, name="strata-collector", daemon=True)
    t.start()
    return t


def main() -> None:
    ap = argparse.ArgumentParser(description="Strata source collector")
    ap.add_argument("--once", action="store_true", help="single pass, then exit")
    args = ap.parse_args()
    col = StrataCollector()
    if args.once:
        print(json.dumps(col.once(), ensure_ascii=False, indent=2))
        col.close()
        return
    print(f"[strata] following {col.events_path} -> {col.db_path}", flush=True)
    try:
        col.run()
    except KeyboardInterrupt:
        pass
    finally:
        col.close()


if __name__ == "__main__":
    main()
