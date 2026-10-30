"""One-off repair of `prompt_total_est` in an existing monitor.db.

Before the fix, `prompt_total_est` came from `processed / progress`, but
`progress` already counts the cached prefix, so the total collapsed to
~`prompt_new_tokens` on every cache hit. The dashboard then showed
"From cache" = f_sim_best * prompt_total_est — a ratio multiplied by a wrong
total — which is why "Prompt total = Prompt new + From cache" did not hold.

Recomputed with the authoritative formula:

    prompt_total = release_n_tokens - gen_tokens
        (slot prompt at release = cached prefix + new tokens + generated)
    cached       = prompt_total - prompt_new_tokens   (>= 0)

Fallback when a task has no release line (aborted / process killed):

    prompt_total = prompt_new_tokens / (1 - f_sim_best)   (f_sim capped at 0.999)
    prompt_total = prompt_new_tokens                      (no cache signal at all)

The API derives "cached" as prompt_total - prompt_new, so only this one column
needs rewriting.

Usage:
    python3 migrate_totals.py [--db data/monitor.db] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB = os.environ.get("LTM_DB", str(BASE_DIR / "data" / "monitor.db"))
F_SIM_CAP = 0.999
AGG = ("SELECT SUM(prompt_new_tokens), SUM(prompt_total_est), "
       "SUM(MAX(prompt_total_est - prompt_new_tokens, 0)) FROM tasks")


def prompt_total(new: int, gen: int, release: int, f_sim) -> int:
    """Full prompt tokens (cached + new) for one task."""
    new, gen, release = int(new or 0), int(gen or 0), int(release or 0)
    if new <= 0:
        return max(0, release - gen)
    total = 0
    if release > 0:
        total = release - gen          # exact: cached + new
    elif f_sim:                        # no release line: estimate from LCP ratio
        fc = min(float(f_sim), F_SIM_CAP)
        if fc > 0:
            total = int(round(new / (1.0 - fc)))
    return max(new, total)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    old_new, old_total, old_cached = conn.execute(AGG).fetchone()

    rows = conn.execute(
        "SELECT id, prompt_new_tokens, gen_tokens, release_total_tokens, "
        "cache_hit_ratio FROM tasks").fetchall()

    updates, new_sum, total_sum, cached_sum = [], 0, 0, 0
    for task_id, new, gen, release, f_sim in rows:
        total = prompt_total(new, gen, release, f_sim)
        cached = max(0, total - int(new or 0))
        updates.append((total, task_id))
        new_sum += int(new or 0)
        total_sum += total
        cached_sum += cached

    print(f"tasks                      : {len(rows)}")
    print(f"prompt new   (sum)         : {new_sum:,} (was {old_new or 0:,})")
    print(f"prompt total before/after  : {old_total or 0:,} -> {total_sum:,} "
          f"(x{total_sum / (old_total or 1):.1f})")
    print(f"prompt cached before/after : {old_cached or 0:,} -> {cached_sum:,}")
    print(f"new + cached == total      : {new_sum + cached_sum == total_sum}")
    if new_sum + cached_sum != total_sum:
        print("WARNING: invariant new + cached == total broken", file=sys.stderr)

    if args.dry_run:
        print("dry run: nothing written")
        conn.close()
        return 0

    with conn:
        conn.executemany(
            "UPDATE tasks SET prompt_total_est = ? WHERE id = ?", updates)
    new2, tot2, cac2 = conn.execute(AGG).fetchone()
    print(f"written. sums now: new={new2:,} total={tot2:,} cached={cac2:,}")
    ok = new2 + cac2 == tot2
    print(f"verified in DB new + cached == total: {ok}")
    conn.close()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
