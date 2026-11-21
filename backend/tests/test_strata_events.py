"""Event parser: admitted→finished pairs, incomplete pairs, gaps.

Fixture (tests/fixtures/events.jsonl, t0 = 1700000000):

    gap 1..40                       the stream starts mid-history
    r1  0.0 admitted  1.0 first_token  20.0 finished   (fully observed)
    r2 10.0 admitted 11.0 first_token  45.0 finished   (overlaps r1: 2 slots)
    r3 100 queued, 100.01 admitted, 101 reading        (no finished)
    gap 51..60                      r3's records lost, r4 at 300 closes it
    r4 300 admitted 310 first_token 400 finished (length)
    r5 500 admitted 501 reading                        (no finished)
"""
import json

import pytest

from conftest import FIXTURES, INSTANCE, T0
from strata_core import DEFAULT_REQUEST_TIMEOUT_S, EventAggregator


def _lines():
    with open(FIXTURES / "events.jsonl") as f:
        return [line for line in f if line.strip()]


def _fed(timeout_s=DEFAULT_REQUEST_TIMEOUT_S):
    agg = EventAggregator(request_timeout_s=timeout_s)
    for line in _lines():
        assert agg.feed_line(line)
    return agg


def test_complete_pairs_only():
    agg = _fed()
    done = {r["request_id"]: r for r in agg.completed}
    assert set(done) == {"r1", "r2", "r4"}
    r1 = done["r1"]
    assert r1["started_at"] == pytest.approx(T0)
    assert r1["first_token_at"] == pytest.approx(T0 + 1.0)
    assert r1["finished_at"] == pytest.approx(T0 + 20.0)
    assert r1["duration_s"] == pytest.approx(20.0)
    assert r1["outcome"] == "stop"
    assert r1["complete"] == 1
    assert done["r4"]["outcome"] == "length"


def test_second_slot_overlap_is_kept_separate():
    agg = _fed()
    done = {r["request_id"]: r for r in agg.completed}
    # both slots busy between 10 and 20 s; the parser must not merge requests
    assert done["r1"]["started_at"] < done["r2"]["started_at"] < done["r1"]["finished_at"]
    assert done["r2"]["finished_at"] > done["r1"]["finished_at"]


def test_incomplete_pairs_are_dropped_by_timeout():
    agg = _fed(timeout_s=120)
    assert {r["request_id"] for r in agg.completed} == {"r1", "r2", "r4"}
    # r3 last event at 101 s, r5 at 501 s
    assert agg.expire(T0 + 101 + 60) == []          # still inside the timeout
    assert sorted(agg.expire(T0 + 501 + 121)) == ["r3", "r5"]
    assert agg.dropped == ["r3", "r5"]
    assert agg.open_requests() == []


def test_gap_without_finish_is_not_a_request():
    """A request that only ever produced `finished` is an orphan, not a row.

    That happens when the collector starts mid-request or the start event fell
    into a gap: fabricating a zero-length request would fake busy time.
    """
    agg = EventAggregator()
    agg.feed({"type": "activity", "instance_id": INSTANCE, "seq": 1,
              "at": T0, "request_id": "x1", "event": "finished", "outcome": "stop"})
    assert agg.completed == []
    assert agg.orphan_finishes == 1


def test_missed_admitted_falls_back_to_reading():
    agg = EventAggregator()
    for i, (ev, dt) in enumerate([("reading", 0.0), ("first_token", 2.0),
                                  ("finished", 9.0)], start=1):
        agg.feed({"type": "activity", "instance_id": INSTANCE, "seq": i,
                  "at": T0 + dt, "request_id": "x", "event": ev, "outcome": "stop"})
    rec, = agg.completed
    assert rec["started_at"] == pytest.approx(T0)
    assert rec["start_event"] == "reading"
    assert rec["duration_s"] == pytest.approx(9.0)


def test_admitted_wins_over_queued():
    agg = EventAggregator()
    events = [("queued", 0.0), ("admitted", 3.0), ("reading", 3.1),
              ("finished", 10.0)]
    for i, (ev, dt) in enumerate(events, start=1):
        agg.feed({"type": "activity", "instance_id": INSTANCE, "seq": i,
                  "at": T0 + dt, "request_id": "x", "event": ev})
    rec, = agg.completed
    # queued means "waiting for a slot", admitted is when the slot is taken
    assert rec["started_at"] == pytest.approx(T0 + 3.0)
    assert rec["start_event"] == "admitted"
    assert rec["duration_s"] == pytest.approx(7.0)


def test_gaps_are_tracked_with_their_time_span():
    agg = _fed()
    gaps = agg.drain()["gaps"]
    assert len(gaps) == 2

    opening, midstream = gaps[0], gaps[1]
    # first records of the stream were never delivered: unknown start
    assert opening["from_seq"] == 1 and opening["to_seq"] == 40
    assert opening["start_at"] is None
    assert opening["end_at"] == pytest.approx(T0)      # closed by seq 41
    # mid-stream hole: bracketed by the last event before and the first after
    assert midstream["from_seq"] == 51 and midstream["to_seq"] == 60
    assert midstream["start_at"] == pytest.approx(T0 + 101.0)
    assert midstream["end_at"] == pytest.approx(T0 + 300.0)


def test_explicit_gap_is_not_duplicated_by_seq_jump():
    agg = _fed()
    assert len(agg.drain()["gaps"]) == 2


def test_seq_jump_without_gap_record_still_counts():
    agg = EventAggregator()
    agg.feed({"type": "activity", "instance_id": INSTANCE, "seq": 1, "at": T0,
              "request_id": "a", "event": "admitted"})
    agg.feed({"type": "activity", "instance_id": INSTANCE, "seq": 9, "at": T0 + 5,
              "request_id": "b", "event": "admitted"})
    gap, = agg.drain()["gaps"]
    assert (gap["from_seq"], gap["to_seq"]) == (2, 8)
    assert gap["start_at"] == pytest.approx(T0)
    assert gap["end_at"] == pytest.approx(T0 + 5)


def test_instance_switch_is_not_glued():
    agg = EventAggregator()
    agg.feed({"type": "activity", "instance_id": "one", "seq": 1, "at": T0,
              "request_id": "a", "event": "admitted"})
    agg.feed({"type": "activity", "instance_id": "one", "seq": 2, "at": T0 + 5,
              "request_id": "a", "event": "finished"})
    # new engine instance, seq restarts from 1: no gap, no merged spans
    agg.feed({"type": "activity", "instance_id": "two", "seq": 1, "at": T0 + 60,
              "request_id": "b", "event": "admitted"})
    agg.feed({"type": "activity", "instance_id": "two", "seq": 2, "at": T0 + 61,
              "request_id": "b", "event": "finished"})
    out = agg.drain()
    assert set(agg.instances) == set()
    assert {r["instance_id"] for r in out["completed"]} == {"one", "two"}
    assert out["gaps"] == []
    assert {r["request_id"]: r["duration_s"] for r in out["completed"]} == \
        {"a": 5.0, "b": 1.0}


def test_instances_spans_are_min_max():
    agg = _fed()
    inst = {i["instance_id"]: i for i in agg.drain()["instances"]}[INSTANCE]
    assert inst["first_seq"] == 41
    assert inst["last_seq"] == 65
    assert inst["first_at"] == pytest.approx(T0)
    assert inst["last_at"] == pytest.approx(T0 + 501.0)


def test_bad_lines_do_not_break_the_stream():
    agg = EventAggregator()
    assert not agg.feed_line("{not json")            # not JSON at all
    assert agg.feed_line('{"type":"activity"}')      # valid JSON, unusable
    assert agg.bad_lines == 2
    assert agg.feed_line(json.dumps({
        "type": "activity", "instance_id": INSTANCE, "seq": 1, "at": T0,
        "request_id": "ok", "event": "admitted"}))
    assert list(agg.open) == ["ok"]


def test_unknown_event_names_are_ignored():
    agg = EventAggregator()
    agg.feed({"type": "activity", "instance_id": INSTANCE, "seq": 1, "at": T0,
              "request_id": "q", "event": "something_new"})
    assert agg.open == {}
    assert agg.bad_lines == 0
