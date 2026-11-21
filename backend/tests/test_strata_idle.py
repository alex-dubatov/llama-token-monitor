"""Idle-window math: merging, threshold, window bounds, two slots, gaps."""
import pytest

from strata_core import (idle_windows, merge_intervals, occupancy_per_bucket,
                         slot_occupancy, split_by_nodata)


def test_merge_touching_and_overlapping():
    assert merge_intervals([(0, 10), (10, 20)]) == [(0, 20)]
    assert merge_intervals([(0, 10), (5, 15), (30, 40)]) == [(0, 15), (30, 40)]
    assert merge_intervals([(10, 20), (0, 5)]) == [(0, 5), (10, 20)]
    # a sub-second scheduling gap is absorbed when a tolerance is given
    assert merge_intervals([(0, 10), (10.2, 20)], tolerance=0.5) == [(0, 20)]


def test_adjacent_busy_intervals_produce_no_idle():
    windows = idle_windows([(0, 10), (10, 20)], 0, 20, min_seconds=1)
    assert windows == []


def test_threshold_hides_short_idle():
    busy = [(0, 10), (70, 100)]
    long_enough = idle_windows(busy, 0, 100, min_seconds=60)
    assert long_enough == [{"from": 10, "to": 70, "seconds": 60, "kind": "idle"}]
    assert idle_windows(busy, 0, 100, min_seconds=61) == []
    # default threshold is 60 s
    assert idle_windows(busy, 0, 100)[0]["seconds"] == 60


def test_window_bounds_clip_leading_and_trailing_idle():
    busy = [(100, 200)]
    windows = idle_windows(busy, 0, 300, min_seconds=10)
    assert [(w["from"], w["to"], w["kind"]) for w in windows] == [
        (0, 100, "idle"), (200, 300, "idle")]
    # intervals outside the window are ignored, not counted as busy
    assert idle_windows([(-500, -400), (400, 500)], 0, 300, min_seconds=10) == \
        [{"from": 0, "to": 300, "seconds": 300, "kind": "idle"}]


def test_two_overlapping_slots_are_not_idle():
    # 0..30 and 10..45 overlap: the machine is busy 0..45 even though the
    # first request ended at 30 s
    windows = idle_windows([(0, 30), (10, 45)], 0, 100, min_seconds=1)
    assert [(w["from"], w["to"]) for w in windows] == [(45, 100)]


def test_slot_occupancy_counts_one_and_two_slots():
    occ = slot_occupancy([(0, 30), (10, 45)], 0, 60)
    assert occ["2"] == pytest.approx(20)     # 10..30 two slots
    assert occ["1"] == pytest.approx(25)     # 0..10 + 30..45
    assert occ["0"] == pytest.approx(15)     # 45..60
    assert sum(occ.values()) == pytest.approx(60)


def test_slot_occupancy_without_intervals_is_all_idle():
    assert slot_occupancy([], 0, 42) == {"0": 42.0, "1": 0.0, "2": 0.0}


def test_idle_over_a_data_gap_is_nodata_not_idle():
    # busy 0..20, then nothing until 400; the log lost records 101..300
    windows = idle_windows([(0, 20), (400, 500)], 0, 600,
                           min_seconds=30, nodata=[(20, 400)])
    assert windows == [
        {"from": 20, "to": 400, "seconds": 380, "kind": "nodata"},
        {"from": 500, "to": 600, "seconds": 100, "kind": "idle"},
    ]


def test_gap_inside_an_idle_span_is_split_out():
    windows = idle_windows([(0, 10), (500, 600)], 0, 600,
                           min_seconds=30, nodata=[(100, 300)])
    assert [(w["from"], w["to"], w["kind"]) for w in windows] == [
        (10, 100, "idle"), (100, 300, "nodata"), (300, 500, "idle")]


def test_short_nodata_is_hidden_by_the_same_threshold():
    # nodata 20..30 splits idle 10..100 into 10..20 and 30..100; the first
    # piece is below the threshold, the second is long enough to be shown
    windows = idle_windows([(0, 10), (100, 200)], 0, 200,
                           min_seconds=60, nodata=[(20, 30)])
    assert [(w["from"], w["to"], w["kind"]) for w in windows] == \
        [(30, 100, "idle")]


def test_split_by_nodata_keeps_edges():
    assert split_by_nodata((0, 10), []) == [(0, 10, "idle")]
    assert split_by_nodata((0, 10), [(3, 5)]) == [
        (0, 3, "idle"), (3, 5, "nodata"), (5, 10, "idle")]
    assert split_by_nodata((0, 10), [(0, 2), (8, 10)]) == [
        (0, 2, "nodata"), (2, 8, "idle"), (8, 10, "nodata")]


def test_occupancy_per_bucket_matches_total():
    intervals = [(0, 30), (10, 45), (100, 130)]
    buckets = occupancy_per_bucket(intervals, 0, 150, 15)
    assert len(buckets) == 10
    total = slot_occupancy(intervals, 0, 150)
    assert sum(b["busy_s"] for b in buckets) == pytest.approx(total["1"] + total["2"])
    assert sum(b["slots_2_s"] for b in buckets) == pytest.approx(total["2"])
    # bucket 0..15: two slots only for 10..15
    assert buckets[0]["busy_s"] == pytest.approx(15)
    assert buckets[0]["slots_2_s"] == pytest.approx(5)
    # bucket 45..60 is idle
    assert buckets[3]["busy_s"] == pytest.approx(0)


def test_occupancy_per_bucket_clips_and_handles_partial_tail():
    buckets = occupancy_per_bucket([(0, 100)], 0, 25, 10)
    assert [round(b["busy_s"], 3) for b in buckets] == [10.0, 10.0, 5.0]
    assert buckets[-1]["to"] == 25
