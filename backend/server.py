"""llama-token-monitor API (FastAPI).

Read-only metrics service on top of the SQLite DB filled by collector.py,
plus a live snapshot of the model currently served (via llama-swap :8080).
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware

from collector import CONFIG, connect

app = FastAPI(title="llama-token-monitor", version="1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

SWAP_URL = os.environ.get("LTM_SWAP_URL", "http://127.0.0.1:8080")
SWAP_KEY = os.environ.get("LTM_SWAP_KEY", "rig-8LsUpcQTmMYe5vYpOrrl3A2CupmIRf1F")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(CONFIG["db_path"])
    conn.row_factory = sqlite3.Row
    return conn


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
    hours: float = Query(24, ge=0.05, le=24 * 30),
    model: Optional[str] = None,
):
    """Aggregate token usage. Returns everything per window plus per-model split."""
    conn = get_db()
    try:
        since = int((time.time() - hours * 3600) * 1000)
        m = " AND model = ?" if model else ""
        params = [since] + ([model] if model else [])

        row = conn.execute(f"""
            SELECT
              COUNT(*) AS requests,
              SUM(completed) AS completed,
              SUM(prompt_new_tokens) AS prompt_new,
              SUM(prompt_total_est) AS prompt_total,
              SUM(CASE WHEN cache_hit_ratio IS NOT NULL
                 THEN cache_hit_ratio * prompt_total_est ELSE 0 END) AS prompt_cached,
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

        by_model = conn.execute(f"""
            SELECT model,
              COUNT(*) AS requests,
              SUM(prompt_new_tokens) AS prompt_new,
              SUM(prompt_total_est) AS prompt_total,
              SUM(CASE WHEN cache_hit_ratio IS NOT NULL
                 THEN cache_hit_ratio * prompt_total_est ELSE 0 END) AS prompt_cached,
              SUM(gen_tokens) AS generated,
              SUM(prompt_ms) AS prompt_ms_sum,
              SUM(gen_ms) AS gen_ms_sum,
              MAX(last_ts) AS last_ts
            FROM tasks WHERE first_ts >= ?{m}
            GROUP BY model ORDER BY requests DESC
        """, params).fetchall()

        d = dict(row)
        # overall speeds: total tokens / total ms
        prefill_s = d["prompt_ms_sum"] / 1000 if d["prompt_ms_sum"] else 0
        gen_s = d["gen_ms_sum"] / 1000 if d["gen_ms_sum"] else 0
        out = {
            "window_hours": hours,
            "model": model,
            "requests": d["requests"] or 0,
            "completed": d["completed"] or 0,
            "truncated": d["truncated"] or 0,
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
                "draft_acceptance": (d["d_acc"] / d["d_gen"]) if d["d_gen"] else None,
            },
            "cache_hit_rate": round(d["prompt_cached"] / d["prompt_total"], 4)
                if d["prompt_total"] else None,
            "by_model": [dict(r) for r in by_model],
            "range": {"from": d["min_ts"], "to": d["max_ts"]},
        }
        return out
    finally:
        conn.close()


# ------------------------------------------------------------- timeseries
@app.get("/api/timeseries")
def timeseries(
    hours: float = Query(24, ge=0.05, le=24 * 30),
    model: Optional[str] = None,
    interval: int = Query(30, ge=1, le=3600),
):
    """Per-interval buckets: tokens, cache hits, speeds, requests."""
    conn = get_db()
    try:
        now = int(time.time() * 1000)
        since = now - int(hours * 3600 * 1000)
        m = " AND model = ?" if model else ""
        params = [since] + ([model] if model else [])
        iv_ms = interval * 1000

        rows = conn.execute(f"""
            SELECT
              (first_ts - first_ts % {iv_ms}) AS bucket,
              COUNT(*) AS requests,
              SUM(prompt_new_tokens) AS prompt_new,
              SUM(prompt_total_est) AS prompt_total,
              SUM(CASE WHEN cache_hit_ratio IS NOT NULL
                 THEN cache_hit_ratio * prompt_total_est ELSE 0 END) AS prompt_cached,
              SUM(gen_tokens) AS generated,
              SUM(prompt_ms) AS prompt_ms_sum,
              SUM(gen_ms) AS gen_ms_sum,
              SUM(draft_accepted) AS d_acc,
              SUM(draft_generated) AS d_gen
            FROM tasks WHERE first_ts >= ?{m}
            GROUP BY bucket ORDER BY bucket
        """, params).fetchall()

        gen = conn.execute(f"""
            SELECT (ts - ts % {iv_ms}) AS bucket,
              AVG(tg3s) AS avg_tg3s, MAX(tg3s) AS max_tg3s, COUNT(*) AS samples
            FROM gen_samples WHERE ts >= ?{m}
            GROUP BY bucket ORDER BY bucket
        """, params).fetchall()
        gmap = {r["bucket"]: dict(r) for r in gen}

        out = []
        first_bucket = since - (since % iv_ms)
        b = first_bucket
        while b <= now:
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
                    "gen_tps": round(r["generated"] / gen_s, 1) if r and gen_s else None,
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
    hours: float = Query(24, ge=0.05, le=24 * 30),
    model: Optional[str] = None,
    limit: int = Query(200, ge=1, le=2000),
):
    conn = get_db()
    try:
        since = int((time.time() - hours * 3600) * 1000)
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
def model_events(hours: float = Query(72, ge=0.05, le=24 * 90)):
    conn = get_db()
    try:
        since = int((time.time() - hours * 3600) * 1000)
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
def cache_events(hours: float = Query(72, ge=0.05, le=24 * 90)):
    conn = get_db()
    try:
        since = int((time.time() - hours * 3600) * 1000)
        rows = conn.execute(
            "SELECT * FROM cache_events WHERE ts >= ? ORDER BY ts DESC LIMIT 500",
            (since,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@app.get("/api/errors")
def errors(hours: float = Query(72, ge=0.05, le=24 * 90), limit: int = 200):
    conn = get_db()
    try:
        since = int((time.time() - hours * 3600) * 1000)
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


# ---------------------------------------------------------------- frontend
# Serve the built React app (frontend/dist) so the whole system runs as a
# single process. Registered last so /api/* routes take precedence.
_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _DIST.is_dir():
    from fastapi.responses import FileResponse, HTMLResponse

    _INDEX = _DIST / "index.html"

    @app.get("/{path:path}")
    def _spa(path: str):
        # asset files resolve directly; anything else falls back to index.html
        candidate = _DIST / path
        if path and candidate.is_file():
            return FileResponse(candidate)
        return HTMLResponse(_INDEX.read_text(encoding="utf-8"))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("LTM_HOST", "127.0.0.1"),
                port=int(os.environ.get("LTM_PORT", "8123")))
