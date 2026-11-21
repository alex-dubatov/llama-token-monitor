"""Strata source: pure logic (no DB, no HTTP, no filesystem).

Everything here works on plain dicts/lists and epoch **seconds** (floats, as
`events.jsonl` writes them). Keeping it free of IO is what makes the event
parser and the idle-window math testable.

Model
-----
`events.jsonl` carries one line per activity event:

    {"type":"activity","instance_id":"…","seq":8148,"at":1795291236.11,
     "request_id":"5b99617926a1","event":"admitted","outcome":null}

Request lifecycle: queued → admitted → reading → first_token → finished.
A request occupies a slot from `admitted` to `finished`; `reading` /
`first_token` / `queued` are fallbacks for the start when `admitted` was
missed (the event service was catching up). `type:"gap"` means events
`from_seq..to_seq` were never delivered — the interval those events would
have covered is *no data*, not idle.

Occupancy
---------
With two slots, concurrent requests are normal: the machine is busy while at
least one request is open. Per-slot *decode* speed cannot be summed across
overlapping requests (that double-counts wall time), so idle windows are
computed from the union of request intervals, and slot occupancy counts how
long 1 or 2 requests were open at once.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

# Request events we understand, in lifecycle order.
EVENTS = ("queued", "admitted", "reading", "first_token", "finished")
# How much each event tells us about when the request started occupying a
# slot: `admitted` is authoritative, the rest only fill gaps.
START_PRIORITY = {"queued": 0, "first_token": 1, "reading": 2, "admitted": 3}
MAX_SLOTS = 2
DEFAULT_REQUEST_TIMEOUT_S = 1800.0


@dataclass
class OpenRequest:
    request_id: str
    instance_id: str
    seq: int
    started_at: float | None = None
    start_event: str | None = None
    first_token_at: float | None = None
    last_event_at: float = 0.0

    def note_start(self, at: float, event: str) -> None:
        prio = START_PRIORITY.get(event, 0)
        if self.started_at is None or prio > START_PRIORITY.get(self.start_event or "", 0):
            self.started_at = at
            self.start_event = event


@dataclass
class EventAggregator:
    """Turns event lines into completed requests, gaps and instance spans.

    Effects are buffered on the instance and drained by the collector:
    `completed` (requests with both a start and a finish), `gaps` (new gap
    records), `gap_closes` ({id, end_at}) and `dropped` (request ids whose
    finish never came inside `request_timeout_s`).

    State is in-memory: after a collector restart the caller is expected to
    replay a short tail of the file to rebuild it (see strata_collector).
    """

    request_timeout_s: float = DEFAULT_REQUEST_TIMEOUT_S
    completed: list[dict] = field(default_factory=list)
    gap_closes: list[dict] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)
    instances: dict[str, dict] = field(default_factory=dict)
    bad_lines: int = 0
    orphan_finishes: int = 0

    def __post_init__(self) -> None:
        self.open: dict[str, OpenRequest] = {}
        self.last_seq: dict[str, int] = {}
        self.last_at: dict[str, float] = {}
        self._open_gap: dict[str, int] = {}   # instance -> gap key
        self._gaps: dict[int, dict] = {}      # gap key -> record (kept for closes)
        self._pending_gaps: list[int] = []    # gap keys not drained yet
        self._gap_seq = 0

    # ------------------------------------------------------------- input
    def feed_line(self, line: str) -> bool:
        """Parse and feed one raw line. Returns False for unparseable lines."""
        line = line.strip()
        if not line:
            return True
        try:
            obj = json.loads(line)
        except ValueError:
            self.bad_lines += 1
            return False
        if not isinstance(obj, dict):
            self.bad_lines += 1
            return False
        self.feed(obj)
        return True

    def feed(self, obj: dict) -> None:
        kind = obj.get("type")
        if kind == "gap":
            inst = obj.get("instance_id")
            # The gap record names the lost seq range but has no time of its
            # own: the last event we saw before it is the best lower bound,
            # the next event will supply the upper one.
            self._add_gap(
                instance_id=inst,
                from_seq=_int(obj.get("from_seq")),
                to_seq=_int(obj.get("to_seq")),
                start_at=self.last_at.get(inst),
                end_at=None,
            )
            return
        if kind != "activity":
            return  # unknown record types are ignored, not errors

        inst = obj.get("instance_id")
        seq = _int(obj.get("seq"))
        at = _float(obj.get("at"))
        if not inst or seq is None or at is None:
            self.bad_lines += 1
            return

        # A seq jump without a gap record still means lost events: model it.
        prev_seq = self.last_seq.get(inst)
        if prev_seq is not None and seq > prev_seq + 1 \
                and not self._gap_covered(inst, prev_seq + 1, seq - 1):
            self._add_gap(inst, prev_seq + 1, seq - 1,
                          start_at=self.last_at.get(inst), end_at=at)
        if prev_seq is None or seq > prev_seq:
            self.last_seq[inst] = seq
        self.last_at[inst] = max(at, self.last_at.get(inst, at))

        rec = self.instances.get(inst)
        if rec is None:
            self.instances[inst] = {
                "instance_id": inst, "first_seq": seq, "last_seq": seq,
                "first_at": at, "last_at": at,
            }
        else:
            rec["first_seq"] = min(rec["first_seq"], seq)
            rec["last_seq"] = max(rec["last_seq"], seq)
            rec["first_at"] = min(rec["first_at"], at)
            rec["last_at"] = max(rec["last_at"], at)

        # First event after a gap closes it: everything between the last
        # known event and this one is "no data".
        if inst in self._open_gap:
            key = self._open_gap.pop(inst)
            self._gaps[key]["end_at"] = at
            self.gap_closes.append({"gap_key": key, "end_at": at})

        rid = obj.get("request_id")
        event = obj.get("event")
        if not rid or event not in EVENTS:
            return

        if event == "finished":
            req = self.open.pop(rid, None)
            if req is None:
                # finish without a start we ever saw (collector started
                # mid-request, or the start was inside a gap)
                self.orphan_finishes += 1
                return
            self._complete(req, at, obj.get("outcome"))
            return

        req = self.open.get(rid)
        if req is None:
            req = OpenRequest(request_id=rid, instance_id=inst, seq=seq)
            self.open[rid] = req
        req.note_start(at, event)
        req.last_event_at = at
        if event == "first_token" and req.first_token_at is None:
            req.first_token_at = at

    # ------------------------------------------------------------ gaps
    def _gap_covered(self, instance_id, from_seq: int, to_seq: int) -> bool:
        """True when an explicit gap record already covers this seq range.

        events.jsonl reports lost records both ways: as a `type:"gap"` line and
        (implicitly) as a seq jump. Without this check every explicit gap would
        also produce an implicit twin.
        """
        for g in self._gaps.values():
            if g["instance_id"] != instance_id:
                continue
            if g["from_seq"] is None or g["to_seq"] is None:
                continue
            if g["from_seq"] <= from_seq and g["to_seq"] >= to_seq:
                return True
        return False

    def _add_gap(self, instance_id, from_seq, to_seq, start_at, end_at) -> None:
        self._gap_seq += 1
        key = self._gap_seq
        self._gaps[key] = {
            "gap_key": key,
            "instance_id": instance_id,
            "from_seq": from_seq,
            "to_seq": to_seq,
            "start_at": start_at,
            "end_at": end_at,
        }
        self._pending_gaps.append(key)
        if end_at is None:
            self._open_gap[instance_id] = key

    def close_open_gaps(self) -> None:
        """Close gaps still waiting for a following event (shutdown/instance
        switch): the last known activity is the best upper bound we have."""
        for inst, key in list(self._open_gap.items()):
            last = self.last_at.get(inst)
            if last is not None:
                self._gaps[key]["end_at"] = last
                self.gap_closes.append({"gap_key": key, "end_at": last})
            self._open_gap.pop(inst, None)

    # -------------------------------------------------------- completion
    def _complete(self, req: OpenRequest, finished_at: float, outcome) -> None:
        if req.started_at is None or finished_at < req.started_at:
            self.dropped.append(req.request_id)
            return
        self.completed.append({
            "request_id": req.request_id,
            "instance_id": req.instance_id,
            "seq": req.seq,
            "started_at": req.started_at,
            "first_token_at": req.first_token_at,
            "finished_at": finished_at,
            "duration_s": finished_at - req.started_at,
            "start_event": req.start_event,
            "outcome": outcome,
            "complete": 1,
        })

    def expire(self, now: float | None = None) -> list[str]:
        """Drop requests that were admitted but never finished.

        An incomplete pair is not a request: without a finish there is no
        duration, no end of the occupied slot and no outcome. Dropping it is
        what keeps a killed engine from leaving phantom rows behind. The
        timeout is measured from the request's last event so a genuinely long
        generation is not cut off at a fixed age.
        """
        if now is None:
            import time
            now = time.time()
        gone = []
        for rid, req in list(self.open.items()):
            if now - req.last_event_at > self.request_timeout_s:
                self.open.pop(rid, None)
                self.dropped.append(rid)
                gone.append(rid)
        return gone

    # ------------------------------------------------------------ output
    def drain(self) -> dict:
        """Take the buffered effects, leaving the request state in place."""
        out = {
            "completed": self.completed,
            "gaps": [self._gaps[k] for k in self._pending_gaps],
            "gap_closes": self.gap_closes,
            "dropped": self.dropped,
            "instances": list(self.instances.values()),
        }
        self.completed = []
        self.gap_closes = []
        self.dropped = []
        self.instances = {}
        self._pending_gaps = []
        # keep `_gaps` so a still-open gap can be closed by a later event;
        # discontinuity records are rare, so this does not grow unboundedly
        # in practice (one per lost seq range).
        return out

    def open_requests(self) -> list[OpenRequest]:
        return list(self.open.values())


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------- intervals
def merge_intervals(intervals, tolerance: float = 0.0) -> list[tuple[float, float]]:
    """Union of [start, end] intervals; touching ones merge into one span.

    `tolerance` merges intervals separated by a gap shorter than it, which is
    how sub-second scheduling noise between back-to-back requests does not
    turn into hundreds of "idle" slivers.
    """
    iv = sorted((float(a), float(b)) for a, b in intervals if b is not None and b > a)
    out: list[tuple[float, float]] = []
    for a, b in iv:
        if out and a <= out[-1][1] + tolerance:
            if b > out[-1][1]:
                out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def clip_intervals(intervals, lo: float, hi: float) -> list[tuple[float, float]]:
    out = []
    for a, b in intervals:
        if b is None or b <= lo or a >= hi:
            continue
        out.append((max(a, lo), min(b, hi)))
    return out


def slot_occupancy(intervals, lo: float, hi: float, max_slots: int = MAX_SLOTS) -> dict:
    """How many seconds 0 / 1 / 2+ requests were open inside [lo, hi]."""
    iv = clip_intervals(intervals, lo, hi)
    if not iv:
        return {"0": max(0.0, hi - lo), "1": 0.0, "2": 0.0}
    marks: list[tuple[float, int]] = []
    for a, b in iv:
        marks.append((a, 1))
        marks.append((b, -1))
    # +1 before -1 at the same instant: back-to-back requests stay busy
    marks.sort(key=lambda m: (m[0], -m[1]))
    acc = {0: 0.0, 1: 0.0, 2: 0.0}
    cur = 0
    prev = lo
    for t, delta in marks:
        if t > prev:
            # occupancy is clamped at `max_slots` for reporting, but `cur`
            # keeps counting so leaving one of three overlapping requests
            # still lands on the right bucket
            acc[min(cur, max_slots)] += t - prev
        cur += delta
        prev = t
    if hi > prev:
        acc[min(cur, max_slots)] += hi - prev
    return {str(k): round(v, 3) for k, v in acc.items()}


def split_by_nodata(span, nodata):
    """Split `span` into [(start, end, kind)] where `kind` is 'nodata' for the
    parts covered by a gap in the event log, 'idle' otherwise."""
    a, b = span
    if b <= a:
        return []
    holes = merge_intervals(clip_intervals(nodata, a, b))
    if not holes:
        return [(a, b, "idle")]
    out = []
    cur = a
    for h0, h1 in holes:
        if h0 > cur:
            out.append((cur, h0, "idle"))
        out.append((max(h0, cur), h1, "nodata"))
        cur = max(cur, h1)
    if b > cur:
        out.append((cur, b, "idle"))
    return out


def idle_windows(intervals, lo: float, hi: float, min_seconds: float = 60.0,
                 nodata=(), tolerance: float = 0.0) -> list[dict]:
    """Windows where no slot was busy inside [lo, hi].

    * busy intervals are unioned first — two overlapping slots are one busy
      span, never an idle window (the machine was working);
    * spans covered by a gap in the event log are reported with
      kind='nodata' (there was no work *observed*, which is not the same as
      "there was no work");
    * anything shorter than `min_seconds` is dropped.

    Returns [{from, to, seconds, kind}] sorted by `from`.
    """
    if hi <= lo:
        return []
    busy = merge_intervals(clip_intervals(intervals, lo, hi), tolerance=tolerance)
    spans = []
    cur = lo
    for a, b in busy:
        if a > cur:
            spans.append((cur, a))
        cur = max(cur, b)
    if hi > cur:
        spans.append((cur, hi))
    out = []
    for span in spans:
        for a, b, kind in split_by_nodata(span, nodata):
            seconds = b - a
            if seconds < min_seconds or seconds <= 0:
                continue
            out.append({"from": a, "to": b, "seconds": round(seconds, 3), "kind": kind})
    out.sort(key=lambda w: w["from"])
    return out


def window_bounds(hours: float, now: float) -> tuple[float, float]:
    """[lo, hi] for an hours-long window; hours<=0 means 'all time'."""
    hi = float(now)
    if hours and hours > 0:
        return hi - hours * 3600.0, hi
    return 0.0, hi


def bucket_index(ts: float, lo: float, interval_s: float) -> int:
    return int((ts - lo) // interval_s)


def occupancy_per_bucket(intervals, since: float, until: float,
                         interval_s: float) -> list[dict]:
    """Busy seconds and 2-slot seconds for each fixed bucket in [since, until].

    One sweep over the sorted interval endpoints, so the cost does not explode
    on long windows (a month of requests × hourly buckets). Slot occupancy is
    clamped at 2.
    """
    if interval_s <= 0 or until <= since:
        return []
    marks: list[tuple[float, int]] = []
    for a, b in intervals:
        if b is None:
            continue
        a, b = max(a, since), min(b, until)
        if b > a:
            marks.append((a, 1))
            marks.append((b, -1))
    marks.sort(key=lambda m: (m[0], -m[1]))
    out: list[dict] = []
    idx = 0
    cur = 0
    b0 = since
    # bring occupancy up to date for intervals starting before `since`
    while idx < len(marks) and marks[idx][0] <= since:
        cur += marks[idx][1]
        idx += 1
    while b0 < until:
        b1 = min(b0 + interval_s, until)
        busy = slots2 = 0.0
        local = cur
        t = b0
        j = idx
        while j < len(marks) and marks[j][0] < b1:
            t2, delta = marks[j]
            if t2 > t:
                if local >= 1:
                    busy += t2 - t
                if local >= 2:
                    slots2 += t2 - t
            local += delta
            t = t2
            j += 1
        if b1 > t:
            if local >= 1:
                busy += b1 - t
            if local >= 2:
                slots2 += b1 - t
        while idx < len(marks) and marks[idx][0] < b1:
            cur += marks[idx][1]
            idx += 1
        out.append({"from": b0, "to": b1, "busy_s": round(busy, 3),
                    "slots_2_s": round(slots2, 3),
                    "slots_1_s": round(busy - slots2, 3)})
        b0 = b1
    return out


def weighted_mean(pairs) -> float | None:
    """Sum(value*weight)/sum(weight) — ignoring rows with no weight."""
    num = den = 0.0
    for value, weight in pairs:
        if value is None or not weight or weight <= 0:
            continue
        num += float(value) * float(weight)
        den += float(weight)
    return round(num / den, 3) if den else None


def quantile(values, q: float) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    frac = pos - lo
    return vals[lo] + (vals[hi] - vals[lo]) * frac
