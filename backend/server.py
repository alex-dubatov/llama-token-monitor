"""llama-token-monitor API (FastAPI).

Read-only metrics service on top of the SQLite DB filled by collector.py,
plus a live snapshot of the model currently served (via llama-swap :8080).
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware

import strata_core
import strata_store as store
from collector import CONFIG, connect
from strata_collector import engine_log_totals

app = FastAPI(title="llama-token-monitor", version="1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

# The Strata tables are additive (CREATE ... IF NOT EXISTS + ADD COLUMN), so
# creating them here keeps the API working on a DB that the Strata collector
# has not touched yet. Failure is not fatal: the endpoints return empty data.
try:
    strata_store_conn = store.connect(CONFIG["db_path"])
    strata_store_conn.close()
except Exception:  # noqa: BLE001
    pass

SWAP_URL = os.environ.get("LTM_SWAP_URL", "http://127.0.0.1:8080")
SWAP_KEY = os.environ.get("LTM_SWAP_KEY", "rig-8LsUpcQTmMYe5vYpOrrl3A2CupmIRf1F")


def busy_time_ms(intervals) -> int:
    """Total wall-clock ms covered by any task (interval union).

    llama-server serves several slots concurrently (e.g. n_slots=2), so
    summing per-task durations double-counts overlapped wall time and
    understates machine throughput (tokens per wall second). The union of
    [first_ts, last_ts] intervals is the busy time: tokens / union = the
    real aggregate t/s this box actually produced.
    """
    iv = sorted((a, b) for a, b in intervals if b and b > a)
    total = 0
    e = 0
    for a, b in iv:
        if a > e:
            total += b - a
            e = b
        elif b > e:
            total += b - e
            e = b
    return total


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(CONFIG["db_path"])
    conn.row_factory = sqlite3.Row
    return conn


def _since_ms(hours: float) -> int:
    """Window start in epoch ms; hours<=0 means 'all time' (no lower bound)."""
    return 0 if hours <= 0 else int((time.time() - hours * 3600) * 1000)


def _meta(conn, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


# ------------------------------------------------------------------ status
@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/status")
def status():
    conn = get_db()
    try:
        last_ts = _meta(conn, "last_ts")
        hb = _meta(conn, "collector_heartbeat")
        n_tasks, = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()
        n_models, = conn.execute(
            "SELECT COUNT(DISTINCT model) FROM tasks WHERE model IS NOT NULL"
        ).fetchone()
        hb_age = (time.time() * 1000 - int(hb)) / 1000 if hb else None
        return {
            "db_tasks": n_tasks,
            "db_models": n_models,
            "collector_last_ts": int(last_ts) if last_ts else None,
            "collector_heartbeat_age_s": round(hb_age, 1) if hb_age is not None else None,
            "collector_alive": hb_age is not None and hb_age < 90,
        }
    finally:
        conn.close()


# ----------------------------------------------------------------- summary
@app.get("/api/summary")
def summary(
    hours: float = Query(24, ge=0, le=24 * 366),
    model: Optional[str] = None,
):
    """Aggregate token usage. hours=0 = all time. Per-model split included."""
    conn = get_db()
    try:
        since = _since_ms(hours)
        m = " AND model = ?" if model else ""
        params = [since] + ([model] if model else [])

        row = conn.execute(f"""
            SELECT
              COUNT(*) AS requests,
              SUM(completed) AS completed,
              SUM(prompt_new_tokens) AS prompt_new,
              SUM(prompt_total_est) AS prompt_total,
              SUM(MAX(prompt_total_est - prompt_new_tokens, 0)) AS prompt_cached,
              SUM(gen_tokens) AS generated,
              SUM(total_tokens) AS total,
              SUM(prompt_ms) AS prompt_ms_sum,
              SUM(gen_ms) AS gen_ms_sum,
              SUM(draft_accepted) AS d_acc,
              SUM(draft_generated) AS d_gen,
              SUM(truncated) AS truncated,
              MIN(first_ts) AS min_ts, MAX(last_ts) AS max_ts
            FROM tasks WHERE first_ts >= ?{m}
        """, params).fetchone()

        # busy time (union of task intervals) and peak concurrency: several
        # slots run at once, so per-task ms sums are NOT wall-clock exclusive.
        ivs = []
        iv_by_model: dict = {}
        for mdl, fts, lts in conn.execute(
                f"SELECT model, first_ts, last_ts FROM tasks WHERE first_ts >= ?{m}",
                params):
            ivs.append((fts, lts))
            iv_by_model.setdefault(mdl, []).append((fts, lts))
        busy = busy_time_ms(ivs)
        # sweep-line: true peak number of simultaneously open tasks
        events: list[tuple[int, int]] = []
        for a, b in ivs:
            if b > a:
                events.append((a, 1)); events.append((b, -1))
        events.sort(key=lambda e: (e[0], e[1]))
        cur = max_conc = 0
        for _, d in events:
            cur += d
            if cur > max_conc:
                max_conc = cur

        by_model = conn.execute(f"""
            SELECT model,
              COUNT(*) AS requests,
              SUM(prompt_new_tokens) AS prompt_new,
              SUM(prompt_total_est) AS prompt_total,
              SUM(MAX(prompt_total_est - prompt_new_tokens, 0)) AS prompt_cached,
              SUM(gen_tokens) AS generated,
              SUM(prompt_ms) AS prompt_ms_sum,
              SUM(gen_ms) AS gen_ms_sum,
              MAX(last_ts) AS last_ts
            FROM tasks WHERE first_ts >= ?{m}
            GROUP BY model ORDER BY requests DESC
        """, params).fetchall()

        # per-model busy time (union of that model's task intervals) so the
        # per-model speed shown below uses wall-clock busy time, not the sum
        # of per-task ms (which double-counts concurrent slots).
        busy_by_model: dict = {}
        for mdl, iv in iv_by_model.items():
            busy_by_model[mdl] = busy_time_ms(iv)

        d = dict(row)
        # per-task totals: sum of each task's own (tokens / task time) ms.
        # With concurrent slots this is NOT wall-clock exclusive — use the
        # busy-time union below for machine throughput.
        prefill_s = d["prompt_ms_sum"] / 1000 if d["prompt_ms_sum"] else 0
        gen_s = d["gen_ms_sum"] / 1000 if d["gen_ms_sum"] else 0
        busy_s = busy / 1000
        out = {
            "window_hours": hours,
            "model": model,
            "requests": d["requests"] or 0,
            "completed": d["completed"] or 0,
            "truncated": d["truncated"] or 0,
            "concurrency": {"busy_time_s": int(busy_s), "peak": max_conc},
            "tokens": {
                "prompt_total": d["prompt_total"] or 0,
                "prompt_new": d["prompt_new"] or 0,
                "prompt_cached": int(d["prompt_cached"] or 0),
                "generated": d["generated"] or 0,
                "total": d["total"] or 0,
            },
            "speeds": {
                "prefill_tps": round(d["prompt_new"] / prefill_s, 1) if prefill_s else None,
                "gen_tps": round(d["generated"] / gen_s, 1) if gen_s else None,
                # aggregate throughput over real wall-clock busy time (slots
                # merged): what this machine actually produced per second
                "gen_tps_wall": round(d["generated"] / busy_s, 1) if busy_s else None,
                "draft_acceptance": (d["d_acc"] / d["d_gen"]) if d["d_gen"] else None,
            },
            "cache_hit_rate": round(d["prompt_cached"] / d["prompt_total"], 4)
                if d["prompt_total"] else None,
            "by_model": [
                {
                    **dict(r),
                    "busy_time_s": int(busy_by_model.get(r["model"], 0) / 1000),
                    "gen_tps_wall": round(r["generated"] / (busy_by_model[r["model"]] / 1000), 1)
                        if r["model"] in busy_by_model and busy_by_model[r["model"]]
                        and r["generated"] else None,
                }
                for r in by_model
            ],
            "range": {"from": d["min_ts"], "to": d["max_ts"]},
        }
        return out
    finally:
        conn.close()


# ------------------------------------------------------------- timeseries
@app.get("/api/timeseries")
def timeseries(
    hours: float = Query(24, ge=0, le=24 * 366),
    model: Optional[str] = None,
    interval: int = Query(30, ge=1, le=3600),
):
    """Per-interval buckets: tokens, cache hits, speeds, requests. hours=0 = all time."""
    conn = get_db()
    try:
        now = int(time.time() * 1000)
        since = _since_ms(hours)
        m = " AND model = ?" if model else ""
        params = [since] + ([model] if model else [])
        iv_ms = interval * 1000

        rows = conn.execute(f"""
            SELECT
              (first_ts - first_ts % {iv_ms}) AS bucket,
              COUNT(*) AS requests,
              SUM(prompt_new_tokens) AS prompt_new,
              SUM(prompt_total_est) AS prompt_total,
              SUM(MAX(prompt_total_est - prompt_new_tokens, 0)) AS prompt_cached,
              SUM(gen_tokens) AS generated,
              SUM(prompt_ms) AS prompt_ms_sum,
              SUM(gen_ms) AS gen_ms_sum,
              SUM(draft_accepted) AS d_acc,
              SUM(draft_generated) AS d_gen
            FROM tasks WHERE first_ts >= ?{m}
            GROUP BY bucket ORDER BY bucket
        """, params).fetchall()
        # per-bucket busy time (union of task intervals starting in the
        # bucket): summing task ms double-counts concurrent slots
        busy_by_bucket: dict = {}
        iv_by_bucket: dict = {}
        for bkt, fts, lts in conn.execute(
                f"SELECT (first_ts - first_ts % {iv_ms}) AS bucket, first_ts, last_ts "
                f"FROM tasks WHERE first_ts >= ?{m}", params):
            iv_by_bucket.setdefault(bkt, []).append((fts, lts))
        for bkt, iv in iv_by_bucket.items():
            busy_by_bucket[bkt] = busy_time_ms(iv)

        gen = conn.execute(f"""
            SELECT (ts - ts % {iv_ms}) AS bucket,
              AVG(tg3s) AS avg_tg3s, MAX(tg3s) AS max_tg3s, COUNT(*) AS samples
            FROM gen_samples WHERE ts >= ?{m}
            GROUP BY bucket ORDER BY bucket
        """, params).fetchall()
        gmap = {r["bucket"]: dict(r) for r in gen}

        out = []
        if since <= 0:
            # all time: span the buckets that actually have data, not epoch 0
            all_buckets = sorted({r["bucket"] for r in rows} | set(gmap))
            first_bucket = all_buckets[0] if all_buckets else now
            last_bucket = all_buckets[-1] if all_buckets else now
        else:
            first_bucket = since - (since % iv_ms)
            last_bucket = now
        b = first_bucket
        while b <= last_bucket:
            r = next((dict(x) for x in rows if x["bucket"] == b), None)
            g = gmap.get(b)
            if r or g:
                prefill_s = r["prompt_ms_sum"] / 1000 if r and r["prompt_ms_sum"] else 0
                gen_s = r["gen_ms_sum"] / 1000 if r and r["gen_ms_sum"] else 0
                out.append({
                    "ts": b,
                    "requests": r["requests"] if r else 0,
                    "prompt_new": r["prompt_new"] if r else 0,
                    "prompt_total": r["prompt_total"] if r else 0,
                    "prompt_cached": int(r["prompt_cached"] or 0) if r else 0,
                    "generated": r["generated"] if r else 0,
                    "prefill_tps": round(r["prompt_new"] / prefill_s, 1)
                        if r and prefill_s else None,
                    "gen_tps": round(r["generated"] / gen_s, 1)
                        if r and gen_s else None,
                    "gen_tps_wall": round(r["generated"] / (busy_by_bucket[b] / 1000), 1)
                        if r and r["generated"] and busy_by_bucket.get(b) else None,
                    "gen_tps_live": g["avg_tg3s"] if g else None,
                    "gen_tps_max": g["max_tg3s"] if g else None,
                    "draft_acceptance": (r["d_acc"] / r["d_gen"]) if r and r["d_gen"] else None,
                })
            b += iv_ms
        return {"interval_s": interval, "points": out}
    finally:
        conn.close()


# ------------------------------------------------------------------ tasks
@app.get("/api/tasks")
def tasks(
    hours: float = Query(24, ge=0, le=24 * 366),
    model: Optional[str] = None,
    limit: int = Query(200, ge=1, le=2000),
):
    conn = get_db()
    try:
        since = _since_ms(hours)
        m = " AND model = ?" if model else ""
        params = [since] + ([model] if model else [])
        rows = conn.execute(f"""
            SELECT * FROM tasks
            WHERE first_ts >= ?{m}
            ORDER BY first_ts DESC LIMIT ?
        """, params + [limit]).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# --------------------------------------------------------- model lifecycle
@app.get("/api/model-events")
def model_events(hours: float = Query(72, ge=0, le=24 * 366)):
    conn = get_db()
    try:
        since = _since_ms(hours)
        rows = conn.execute(
            "SELECT * FROM model_events WHERE ts >= ? ORDER BY ts DESC LIMIT 500",
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/live-models")
def live_models():
    """Currently loaded/unloaded models from llama-swap itself."""
    try:
        r = httpx.get(f"{SWAP_URL}/v1/models",
                      headers={"Authorization": f"Bearer {SWAP_KEY}"}, timeout=3)
        data = r.json().get("data", [])
        return [
            {"id": m["id"], "name": m.get("name"),
             "status": (m.get("status") or {}).get("value")}
            for m in data
        ]
    except Exception as e:  # noqa: BLE001
        return {"error": f"llama-swap unreachable: {e}"}


# ------------------------------------------------------------- cache errors
@app.get("/api/cache-events")
def cache_events(hours: float = Query(72, ge=0, le=24 * 366)):
    conn = get_db()
    try:
        since = _since_ms(hours)
        rows = conn.execute(
            "SELECT * FROM cache_events WHERE ts >= ? ORDER BY ts DESC LIMIT 500",
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/errors")
def errors(hours: float = Query(72, ge=0, le=24 * 366), limit: int = 200):
    conn = get_db()
    try:
        since = _since_ms(hours)
        rows = conn.execute(
            f"SELECT * FROM errors WHERE ts >= ? ORDER BY ts DESC LIMIT {int(limit)}",
            (since,),
        ).fetchall()
        rows += conn.execute(
            f"SELECT model, ts, code AS task, err AS message, 'process_exit' AS kind "
            f"FROM process_exits WHERE ts >= ? ORDER BY ts DESC LIMIT {int(limit)}",
            (since,),
        ).fetchall()
        rows.sort(key=lambda r: r["ts"], reverse=True)
        return [dict(r) for r in rows[:limit]]
    finally:
        conn.close()


@app.get("/api/models-known")
def models_known():
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT DISTINCT model FROM tasks WHERE model IS NOT NULL ORDER BY model"
        ).fetchall()
        ev = conn.execute(
            "SELECT DISTINCT model FROM model_events WHERE model IS NOT NULL ORDER BY model"
        ).fetchall()
        known = sorted({r[0] for r in rows} | {r[0] for r in ev})
        return known
    finally:
        conn.close()


# ----------------------------------------------------------- idle (llama-swap)
@app.get("/api/idle")
def idle_windows_endpoint(
    hours: float = Query(24, ge=0, le=24 * 366),
    min_s: float = Query(60, ge=0, le=86400),
):
    """Windows with no request running, for the dashed idle markers.

    `kind` is always 'idle' for llama-swap: its journal has no notion of a
    data gap, so "no rows" can only mean "no work". Timestamps in ms.
    """
    conn = get_db()
    try:
        until_s = time.time()
        since_s = until_s - hours * 3600 if hours > 0 else 0.0
        rows = conn.execute(
            "SELECT first_ts, last_ts FROM tasks "
            "WHERE last_ts >= ? AND first_ts IS NOT NULL AND last_ts > first_ts "
            "ORDER BY first_ts",
            (since_s * 1000,),
        ).fetchall()
        intervals = [(r[0] / 1000.0, r[1] / 1000.0) for r in rows]
        data_from = min((a for a, _ in intervals), default=None)
        lo = since_s if since_s > 0 else (data_from or until_s)
        windows = strata_core.idle_windows(intervals, lo, until_s, min_seconds=min_s)
        return {
            "source": "llama-swap",
            "from": int(lo * 1000),
            "to": int(until_s * 1000),
            "min_seconds": min_s,
            "windows": [
                {"from": int(w["from"] * 1000), "to": int(w["to"] * 1000),
                 "seconds": w["seconds"], "kind": w["kind"]}
                for w in windows
            ],
            "incomplete": False,
        }
    finally:
        conn.close()


# ------------------------------------------------------------------- strata
STRATA_WINDOWS = {"1h": 1, "6h": 6, "12h": 12, "1d": 24, "3d": 72, "7d": 168,
                  "14d": 336, "30d": 720, "all": 0}
STRATA_URL = os.environ.get("LTM_STRATA_URL", "http://127.0.0.1:8082/metrics")
_LIVE_CACHE: dict = {"at": 0.0, "data": None}


def _strata_window(window: Optional[str], hours: Optional[float]) -> tuple[float, float, str, float]:
    """(since_s, until_s, label, hours) — hours<=0 means 'all time'."""
    if hours is not None:
        label = "all" if hours <= 0 else f"{hours:g}h"
        h = float(hours)
    else:
        label = (window or "1d").strip().lower()
        if label not in STRATA_WINDOWS:
            label = "1d"
        h = float(STRATA_WINDOWS[label])
    until = time.time()
    return (0.0 if h <= 0 else until - h * 3600.0), until, label, h


def strata_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(CONFIG["db_path"], timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


@app.get("/api/strata/status")
def strata_status():
    """Collector liveness + source reachability (not cached)."""
    conn = strata_connect()
    try:
        hb = store.meta_get(conn, "strata_heartbeat")
        raw = store.meta_get(conn, "strata_status")
        status = json.loads(raw) if raw else {}
        n_req, = conn.execute("SELECT COUNT(*) FROM strata_requests").fetchone()
        n_gap, = conn.execute("SELECT COUNT(*) FROM strata_gaps").fetchone()
        n_inst, = conn.execute("SELECT COUNT(*) FROM strata_instances").fetchone()
        data_from, data_to, _ = store.coverage(conn)
        hb_age = (time.time() * 1000 - int(hb)) / 1000 if hb else None
        live = _strata_live(ttl=2.0)
        return {
            "collector_alive": hb_age is not None and hb_age < 90,
            "heartbeat_age_s": round(hb_age, 1) if hb_age is not None else None,
            "source_available": bool(live and not live.get("unavailable")),
            "live": live,
            "db_requests": n_req,
            "db_gaps": n_gap,
            "db_instances": n_inst,
            "coverage": {"from": _ms(data_from), "to": _ms(data_to)},
            "last_error": status.get("last_error"),
            "open_requests": status.get("open_requests"),
            "cursor": status.get("cursor"),
            "events_path": status.get("events_path"),
        }
    finally:
        conn.close()


def _strata_live(ttl: float = 1.5) -> dict:
    """Latest /metrics payload (2 s poll on Strata, tiny cache here)."""
    now = time.time()
    if _LIVE_CACHE["data"] is not None and now - _LIVE_CACHE["at"] < ttl:
        return _LIVE_CACHE["data"]
    try:
        r = httpx.get(STRATA_URL, timeout=2.5)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise ValueError("unexpected payload")
        data = dict(data)
        data["unavailable"] = False
        data["fetched_at"] = int(now * 1000)
    except Exception as exc:  # noqa: BLE001 - source may be down
        data = {"unavailable": True, "error": f"{exc.__class__.__name__}: {exc}"}
    _LIVE_CACHE.update(at=now, data=data)
    return data


def _ms(seconds):
    return None if seconds is None else int(round(float(seconds) * 1000))


def _strata_completeness(conn, since: float, until: float) -> dict:
    gaps = store.gap_rows(conn)
    spans, open_start = store.gap_spans(gaps, since, until)
    data_from, data_to, _ = store.coverage(conn)
    in_window = [g for g in gaps
                 if (g["end_at"] is None or g["end_at"] >= since)
                 and (g["start_at"] is None or g["start_at"] <= until)]
    note = None
    if in_window:
        note = (f"{len(in_window)} gap(s) in the event log: records were lost, "
                "so idle time inside them is unknown, not zero")
    elif open_start:
        note = ("the event log starts mid-stream: everything before its first "
                "record is unknown")
    return {
        "incomplete": bool(in_window) or open_start,
        "coverage_from": _ms(data_from),
        "coverage_to": _ms(data_to),
        "gaps": [
            {
                "from": _ms(g["start_at"]),
                "to": _ms(g["end_at"]),
                "from_seq": g["from_seq"],
                "to_seq": g["to_seq"],
                "instance_id": g["instance_id"],
            }
            for g in in_window
        ],
        "nodata": [{"from": _ms(a), "to": _ms(b)} for a, b in spans],
        "note": note,
    }


@app.get("/api/strata/summary")
def strata_summary(
    window: Optional[str] = Query("1d"),
    hours: Optional[float] = Query(None, ge=0, le=24 * 366),
):
    since, until, label, h = _strata_window(window, hours)
    conn = strata_connect()
    try:
        if h <= 0 or since <= 0:
            data_from, _, _ = store.coverage(conn)
            since = data_from or (until - 24 * 3600)
        rows = store.window_requests(conn, since, until)
        occ = strata_core.slot_occupancy(store.all_intervals(conn), since, until)

        prompt = sum(r["prompt_tokens"] or 0 for r in rows)
        cached = sum(r["reused_tokens"] or 0 for r in rows)
        generated = sum(r["gen_tokens"] or 0 for r in rows)
        with_tokens = sum(1 for r in rows if r["prompt_tokens"] is not None)
        decode_tps = strata_core.weighted_mean(
            (r["decode_tok_s"], r["gen_tokens"] or 1) for r in rows)
        decode_mean = strata_core.weighted_mean((r["decode_tok_s"], 1) for r in rows)
        prefill_tps = strata_core.weighted_mean(
            (r["prefill_tok_s"], (r["prompt_tokens"] or 0) - (r["reused_tokens"] or 0))
            for r in rows)
        prompt_ms = sum(r["prompt_ms"] or 0 for r in rows)
        decode_ms = sum(r["decode_ms"] or 0 for r in rows)
        busy_s = (until - since) - (occ.get("0") or 0)

        snap = store.metrics_snapshot(conn)
        totals = (snap or {}).get("payload", {}).get("totals")
        return {
            "source": "strata",
            "window": label,
            "window_hours": h,
            "from": _ms(since),
            "to": _ms(until),
            "requests": len(rows),
            "requests_with_tokens": with_tokens,
            "tokens": {
                "prompt_total": prompt,
                "prompt_new": max(prompt - cached, 0),
                "prompt_cached": cached,
                "generated": generated,
                "total": prompt + generated,
            },
            "speeds": {
                "decode_tps": decode_tps,
                "decode_tps_mean": decode_mean,
                "prefill_tps": prefill_tps,
                "decode_s": round(decode_ms / 1000.0, 1),
                "prefill_s": round(prompt_ms / 1000.0, 1),
            },
            "cache_hit_rate": round(cached / prompt, 4) if prompt else None,
            "occupancy": {
                "span_s": round(until - since, 1),
                "busy_s": round(busy_s, 1),
                "idle_s": occ.get("0"),
                "slots_1_s": occ.get("1"),
                "slots_2_s": occ.get("2"),
            },
            "errors": sum(1 for r in rows if r["outcome"] not in (None, "stop", "length")),
            "instances": [
                {"instance_id": i["instance_id"], "first_at": _ms(i["first_at"]),
                 "last_at": _ms(i["last_at"]),
                 "first_seq": i["first_seq"], "last_seq": i["last_seq"]}
                for i in store.instances(conn)
            ],
            "totals_since_engine": totals,
            "metrics_age_s": round(time.time() - snap["ts"], 1) if snap else None,
            "engine_log_reference": engine_log_totals(),
            "completeness": _strata_completeness(conn, since, until),
        }
    finally:
        conn.close()


@app.get("/api/strata/series")
def strata_series(
    window: Optional[str] = Query("1d"),
    hours: Optional[float] = Query(None, ge=0, le=24 * 366),
    interval: Optional[int] = Query(None, ge=1, le=86400),
):
    since, until, label, h = _strata_window(window, hours)
    conn = strata_connect()
    try:
        if h <= 0 or since <= 0:
            data_from, _, _ = store.coverage(conn)
            since = data_from or (until - 24 * 3600)
        iv = interval or (60 if h <= 48 else 300 if h <= 24 * 9 else 3600)
        # A window can span years while the dashboard asks for 1-minute
        # buckets: cap the point count so the response stays renderable.
        span = until - since
        if span / iv > 2000:
            iv = int(span / 2000) + 1
        rows = store.window_requests(conn, since, until)
        occ = strata_core.occupancy_per_bucket(store.all_intervals(conn), since, until, iv)
        buckets: dict[int, dict] = {}
        for r in rows:
            if r["started_at"] < since:
                continue        # started before the window; occupies a slot
            k = strata_core.bucket_index(r["started_at"], since, iv)
            b = buckets.setdefault(k, {"requests": 0, "prompt": 0, "reused": 0,
                                       "generated": 0, "decode": [], "duration": 0.0})
            b["requests"] += 1
            b["prompt"] += r["prompt_tokens"] or 0
            b["reused"] += r["reused_tokens"] or 0
            b["generated"] += r["gen_tokens"] or 0
            b["duration"] += r["duration_s"] or 0.0
            if r["decode_tok_s"] is not None:
                b["decode"].append((r["decode_tok_s"], r["gen_tokens"] or 1))
        points = []
        for k, o in enumerate(occ):
            b = buckets.get(k, {"requests": 0, "prompt": 0, "reused": 0,
                                "generated": 0, "decode": [], "duration": 0.0})
            busy = o["busy_s"]
            points.append({
                "ts": _ms(o["from"]),
                "to_ts": _ms(o["to"]),
                "requests": b["requests"],
                "prompt_tokens": b["prompt"],
                "reused_tokens": b["reused"],
                "gen_tokens": b["generated"],
                "busy_s": busy,
                "slots_1_s": o["slots_1_s"],
                "slots_2_s": o["slots_2_s"],
                # slots actually busy at some point inside the bucket (0..2)
                "slots_mean": round(busy / iv, 3),
                "tok_s": round(b["generated"] / busy, 1) if busy else None,
                "decode_tps": strata_core.weighted_mean(b["decode"]),
            })
        return {
            "source": "strata",
            "window": label,
            "interval_s": iv,
            "from": _ms(since),
            "to": _ms(until),
            "points": points,
            "completeness": _strata_completeness(conn, since, until),
        }
    finally:
        conn.close()


@app.get("/api/strata/idle")
def strata_idle(
    window: Optional[str] = Query("1d"),
    hours: Optional[float] = Query(None, ge=0, le=24 * 366),
    min_s: float = Query(60, ge=0, le=86400),
):
    since, until, label, h = _strata_window(window, hours)
    conn = strata_connect()
    try:
        if h <= 0 or since <= 0:
            data_from, _, _ = store.coverage(conn)
            since = data_from or (until - 24 * 3600)
        data = store.idle_windows_for(conn, since, until, min_seconds=min_s)
        comp = _strata_completeness(conn, since, until)
        return {
            "source": "strata",
            "window": label,
            "from": _ms(since),
            "to": _ms(until),
            "min_seconds": min_s,
            "windows": [
                {"from": _ms(w["from"]), "to": _ms(w["to"]),
                 "seconds": w["seconds"], "kind": w["kind"]}
                for w in data["windows"]
            ],
            "nodata": comp["nodata"],
            "data_from": _ms(data["coverage_from"]),
            "data_to": _ms(data["coverage_to"]),
            "incomplete": comp["incomplete"],
            "note": comp["note"],
        }
    finally:
        conn.close()


@app.get("/api/strata/live")
def strata_live():
    return _strata_live(ttl=1.0)


# ---------------------------------------------------------------- frontend
# Serve the built React app (frontend/dist) so the whole system runs as a
# single process. Registered last so /api/* routes take precedence.
_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _DIST.is_dir():
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

    _INDEX = _DIST / "index.html"

    @app.get("/{path:path}")
    def _spa(path: str):
        # unknown API routes must answer JSON, never the SPA shell: the old
        # build served index.html for /api/strata/* and the client died with
        # "Unexpected token '<'" instead of a usable 404.
        if path == "api" or path.startswith("api/"):
            return JSONResponse(
                {"detail": "unknown API endpoint", "path": "/" + path}, status_code=404
            )
        # asset files resolve directly; anything else falls back to index.html
        candidate = _DIST / path
        if path and candidate.is_file():
            return FileResponse(candidate)
        return HTMLResponse(_INDEX.read_text(encoding="utf-8"))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("LTM_HOST", "127.0.0.1"),
                port=int(os.environ.get("LTM_PORT", "8123")))
