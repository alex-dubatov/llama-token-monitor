"""Strata collector + API integration on the events.jsonl fixture."""
import json
import os
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from conftest import FIXTURES, T0
from strata_collector import EventTail, StrataCollector

DEAD_METRICS = "http://127.0.0.1:9/metrics"     # nothing listens on port 9


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Point the monitor at a throwaway DB (server and collector share CONFIG)."""
    import collector
    import server

    db = tmp_path / "monitor.db"
    monkeypatch.setitem(collector.CONFIG, "db_path", str(db))
    # never reach the live Strata in tests: the box this runs on may have it up
    monkeypatch.setattr(server, "STRATA_URL", DEAD_METRICS)
    monkeypatch.setattr(server, "_LIVE_CACHE", {"at": 0.0, "data": None})
    return db


def _collect(db, **kwargs):
    col = StrataCollector(
        db_path=str(db), events_path=str(FIXTURES / "events.jsonl"),
        metrics_url=kwargs.pop("metrics_url", DEAD_METRICS), poll_sec=0,
        flush_sec=0, **kwargs)
    stats = col.once()
    return col, stats


def _rows(db, sql):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


def test_collector_writes_requests_gaps_and_instances(env):
    col, stats = _collect(env)
    col.close()
    rows = _rows(env, "SELECT * FROM strata_requests ORDER BY started_at")
    assert [r["request_id"] for r in rows] == ["r1", "r2", "r4"]
    assert rows[0]["duration_s"] == pytest.approx(20.0)
    assert rows[0]["outcome"] == "stop"
    assert rows[2]["outcome"] == "length"
    assert stats["requests"] == 3
    gaps = _rows(env, "SELECT * FROM strata_gaps ORDER BY from_seq")
    assert len(gaps) == 2
    assert gaps[0]["start_at"] is None          # opening gap: unknown start
    assert gaps[1]["start_at"] == pytest.approx(T0 + 101)
    assert gaps[1]["end_at"] == pytest.approx(T0 + 300)
    inst, = _rows(env, "SELECT * FROM strata_instances")
    assert (inst["first_seq"], inst["last_seq"]) == (41, 65)


def test_unreachable_source_does_not_fabricate_rows(env):
    col, stats = _collect(env)
    col.close()
    assert stats["metrics_fail"] == 1
    assert stats["metrics_ok"] == 0
    status = json.loads(_rows(env, "SELECT value FROM meta WHERE key='strata_status'")[0]["value"])
    assert status["available"] is False
    assert "source unavailable" in status["last_error"]
    # no token columns invented, and no extra request rows
    assert _rows(env, "SELECT COUNT(*) AS n FROM strata_requests")[0]["n"] == 3
    assert _rows(env,
                 "SELECT COUNT(*) AS n FROM strata_requests WHERE prompt_tokens IS NOT NULL"
                 )[0]["n"] == 0


def test_second_pass_is_idempotent(env):
    col, _ = _collect(env)
    col.close()
    before = _rows(env, "SELECT COUNT(*) AS n FROM strata_requests")[0]["n"]
    col, stats = _collect(env)
    col.close()
    assert _rows(env, "SELECT COUNT(*) AS n FROM strata_requests")[0]["n"] == before
    assert len(_rows(env, "SELECT * FROM strata_gaps")) == 2
    assert stats["requests"] == 0        # nothing new after the cursor


def test_metrics_join_fills_tokens_without_touching_timings(env):
    col, _ = _collect(env)
    started = _rows(env, "SELECT started_at, finished_at FROM strata_requests "
                         "WHERE request_id='r4'")[0]
    payload = {
        "totals": {"since": T0, "requests": 4, "prompt_tokens": 10, "reused": 5,
                   "output_tokens": 7},
        "requests": [
            {"id": "r4", "time": started["finished_at"] + 30, "duration_s": 4711,
             "prompt_tokens": 1000, "reused": 750, "prompt_read": 250,
             "prompt_ms": 500.0, "decode_ms": 2000.0, "output_tokens": 100,
             "decode_tok_s": 50.0, "hit_rate": 0.75, "finish": "length"},
            # a request the event log never delivered (engine ran before the
            # events service was installed): kept, marked incomplete
            {"id": "old1", "time": T0 + 9000, "duration_s": 12.0,
             "prompt_tokens": 10, "reused": 0, "output_tokens": 3,
             "decode_tok_s": 20.0, "finish": "stop"},
        ],
    }
    col._store_metrics(payload)
    col.conn.commit()
    col.close()

    r4 = _rows(env, "SELECT * FROM strata_requests WHERE request_id='r4'")[0]
    assert r4["started_at"] == pytest.approx(started["started_at"])
    assert r4["finished_at"] == pytest.approx(started["finished_at"])
    assert r4["prompt_tokens"] == 1000
    assert r4["reused_tokens"] == 750
    assert r4["gen_tokens"] == 100
    assert r4["prefill_tok_s"] == pytest.approx(500.0)   # 250 tok / 0.5 s
    assert r4["hit_rate"] == pytest.approx(0.75)
    assert r4["complete"] == 1

    old = _rows(env, "SELECT * FROM strata_requests WHERE request_id='old1'")[0]
    assert old["complete"] == 0
    assert old["started_at"] == pytest.approx(T0 + 9000 - 12.0)


def test_api_summary_series_and_idle(env):
    col, _ = _collect(env)
    col.close()
    client = TestClient(__import__("server").app)

    summary = client.get("/api/strata/summary?window=all").json()
    assert summary["requests"] == 3
    assert summary["window"] == "all"
    assert summary["occupancy"]["slots_2_s"] == pytest.approx(10.0, abs=0.01)
    assert summary["completeness"]["incomplete"] is True
    assert summary["completeness"]["coverage_from"] == int(T0 * 1000)
    assert any(g["from_seq"] == 1 for g in summary["completeness"]["gaps"])
    assert summary["instances"][0]["last_seq"] == 65

    series = client.get("/api/strata/series?window=all").json()
    assert 0 < len(series["points"]) <= 2001
    assert series["points"][0]["ts"] == int(T0 * 1000)
    # generous bucket at this span, but the two-slot overlap must survive
    assert sum(p["slots_2_s"] for p in series["points"]) == pytest.approx(10.0, abs=0.01)

    idle = client.get("/api/strata/idle?window=all&min_s=30").json()
    kinds = {w["kind"] for w in idle["windows"]}
    assert kinds == {"idle", "nodata"}
    nodata = [w for w in idle["windows"] if w["kind"] == "nodata"]
    assert nodata[0]["from"] == int((T0 + 101) * 1000)
    assert nodata[0]["to"] == int((T0 + 300) * 1000)
    assert idle["windows"][0]["from"] == int((T0 + 45) * 1000)   # first idle
    assert idle["incomplete"] is True
    assert idle["note"]


def test_idle_threshold_is_applied_server_side(env):
    col, _ = _collect(env)
    col.close()
    client = TestClient(__import__("server").app)
    loose = client.get("/api/strata/idle?window=all&min_s=10").json()
    tight = client.get("/api/strata/idle?window=all&min_s=500").json()
    assert len(loose["windows"]) >= len(tight["windows"])
    assert all(w["seconds"] >= 500 for w in tight["windows"])


def test_strata_status_reports_availability(env):
    col, _ = _collect(env)
    col.close()
    client = TestClient(__import__("server").app)
    st = client.get("/api/strata/status").json()
    assert st["collector_alive"] is True
    assert st["db_requests"] == 3
    assert st["db_gaps"] == 2
    assert st["cursor"]["offset"] > 0
    # the test env points metrics at a closed port
    assert st["source_available"] is False
    assert st["live"]["unavailable"] is True


def test_llama_swap_idle_endpoint(env):
    """The same window math is exposed for the journald source (ms in/out)."""
    import collector
    conn = collector.connect(collector.CONFIG["db_path"])
    now_ms = int(time.time() * 1000)
    with conn:
        for i, (a, b) in enumerate([(0, 10_000), (10_000, 20_000),
                                    (100_000, 130_000)]):
            conn.execute(
                "INSERT INTO tasks(model, process_start_ts, task, first_ts, last_ts, completed) "
                "VALUES('m', 0, ?, ?, ?, 1)",
                (i, now_ms - 200_000 + a, now_ms - 200_000 + b))
    conn.close()
    client = TestClient(__import__("server").app)
    body = client.get("/api/idle?hours=0&min_s=30").json()
    assert body["source"] == "llama-swap"
    assert body["incomplete"] is False
    # adjacent tasks are merged (no idle at 20 s); the 80 s hole and the
    # trailing idle up to "now" are the only windows
    assert [w["seconds"] for w in body["windows"]] == pytest.approx([80, 70], abs=0.1)


def test_event_tail_survives_rotation(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"type":"activity","seq":1}\n')
    tail = EventTail(str(path))
    assert tail.read_lines() == ['{"type":"activity","seq":1}']
    assert tail.read_lines() == []
    # an incomplete trailing line is not consumed until its newline arrives
    with open(path, "a") as f:
        f.write('{"type":"activity","seq":2}')
    assert tail.read_lines() == []
    with open(path, "a") as f:
        f.write("\n")
    assert tail.read_lines() == ['{"type":"activity","seq":2}']

    # rotation: inode changes, cursor restarts at 0
    rotated = tmp_path / "events2.jsonl"
    rotated.write_text('{"type":"activity","seq":10}\n')
    # emulate mv: same path, new inode
    tail.path = rotated
    assert tail.read_lines() == ['{"type":"activity","seq":10}']
    assert tail.rotated is True


def test_engine_log_reference_is_token_only():
    """The engine logs have no timestamps: only token counts may be used."""
    from strata_collector import engine_log_totals
    data = engine_log_totals(pattern="/nonexistent/*.engine.log", now=1.0)
    assert data["files"] == 0 and data["error"] is None
    assert set(data) == {"requests", "prompt_tokens", "reused_tokens",
                         "generated", "files", "error"}


def test_unknown_api_path_answers_json_not_spa(env):
    """A stale/partial backend must not answer /api/* with index.html.

    The SPA catch-all used to swallow unknown API routes, so the client died on
    `Unexpected token '<'` after /api/strata/* was added to the frontend only.
    """
    import server

    client = TestClient(server.app)
    r = client.get("/api/strata/does-not-exist")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["detail"] == "unknown API endpoint"
    # the SPA itself still works
    root = client.get("/")
    assert root.status_code == 200
    assert "text/html" in root.headers["content-type"]
