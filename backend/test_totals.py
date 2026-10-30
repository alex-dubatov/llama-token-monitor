"""Invariant test: prompt_total == prompt_new + cached, from real log lines.

The three dashboard cards must satisfy exactly what llama.cpp counts:

    prompt_tokens_total (= new, cache-excluded) + prompt_tokens_cached_total
        == full request prompt

Sample lines below are copied verbatim from this rig's journal
(`journalctl -u llama-swap`, qwen3.8-27b-q6kl-262k, 2026-10-30 17:12).

Run: python3 test_totals.py
"""
from __future__ import annotations

import sys

from llama_log_parser import LlamaLogParser

P = "2026-10-30T17:12:46+03:00 Alex-U llama-swap[2375]: "

# task 1491513: nearly fully cached prompt (f_sim_best = 0.999),
# 139 new tokens, 968 generated, slot prompt 151888 tokens at release.
CACHED_HIT = [
    P + "[INFO] <qwen3.8-27b-q6kl-262k> Executing start command: /bin/llama-server --port 10017",
    P + "4282.39.950.426 I slot get_availabl: id  0 | task -1 | selected slot by LCP similarity, "
        "f_sim_best = 0.999 (> 0.100 thold), f_keep = 1.000",
    P + "4282.39.951.286 I slot launch_slot_: id  0 | task 1491513 | processing task, is_child = 0",
    P + "4282.42.100.000 I slot print_timing: id  0 | task 1491513 | prompt processing, "
        "n_tokens =   139, progress = 1.00, t =   3.10 s / 44.84 tokens per second",
    P + "4282.53.343.645 I slot print_timing: id  0 | task 1491513 | prompt eval time = "
        "3175.71 ms /   139 tokens (   22.85 ms per token,    43.77 tokens per second)",
    P + "4282.53.343.647 I slot print_timing: id  0 | task 1491513 |        eval time = "
        "46305.31 ms /   968 tokens (   47.84 ms per token,    20.91 tokens per second)",
    P + "4282.53.343.648 I slot print_timing: id  0 | task 1491513 |       total time = "
        "49481.02 ms /  1107 tokens",
    P + "4282.53.347.030 I slot      release: id  0 | task 1491513 | "
        "stop processing: n_tokens = 151888, truncated = 0",
]

# task 1461401: fresh conversation, nothing cached; the forced-token rule makes
# the slot prompt one token longer than new + generated -> cached must clamp to 0.
COLD = [
    P + "[INFO] <qwen3.8-27b-q6kl-262k> Executing start command: /bin/llama-server --port 10017",
    P + "1000.00.000.000 I slot get_availabl: id  0 | task -1 | selected slot by LRU, t_last = -1",
    P + "1000.00.000.001 I slot launch_slot_: id  0 | task 1461401 | processing task, is_child = 0",
    P + "1005.00.000.000 I slot print_timing: id  0 | task 1461401 | prompt eval time = "
        "100000.00 ms / 42129 tokens (    2.37 ms per token,   421.29 tokens per second)",
    P + "1020.00.000.000 I slot print_timing: id  0 | task 1461401 |        eval time = "
        "40000.00 ms / 16237 tokens (    2.46 ms per token,   405.93 tokens per second)",
    P + "1020.01.000.000 I slot      release: id  0 | task 1461401 | "
        "stop processing: n_tokens = 58366, truncated = 0",
]

# no release line (process killed mid-request): f_sim fallback
ABORTED = [
    P + "[INFO] <qwen3.8-27b-q6kl-262k> Executing start command: /bin/llama-server --port 10017",
    P + "2000.00.000.000 I slot get_availabl: id  0 | task -1 | selected slot by LCP similarity, "
        "f_sim_best = 0.500 (> 0.100 thold), f_keep = 1.000",
    P + "2000.00.000.001 I slot launch_slot_: id  0 | task 77 | processing task, is_child = 0",
    P + "2003.00.000.000 I slot print_timing: id  0 | task 77 | prompt eval time = "
        "10000.00 ms / 1000 tokens (   10.00 ms per token,   100.00 tokens per second)",
]

FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main() -> int:
    cases = [
        ("cache hit (release line)", CACHED_HIT, 1491513, 150920, 150781),
        ("cold prompt (release line)", COLD, 1461401, 42129, 0),
        ("aborted, f_sim fallback", ABORTED, 77, 2000, 1000),
    ]
    for name, lines, task_id, want_total, want_cached in cases:
        p = LlamaLogParser()
        res = p.feed(iter(lines))
        t = next((x for x in res.tasks if x.task == task_id), None)
        check(t is not None, f"{name}: task {task_id} parsed")
        if t is None:
            continue
        check(t.prompt_total_est == want_total,
              f"{name}: total = {t.prompt_total_est} (want {want_total})")
        check(t.cache_hit_tokens_est == want_cached,
              f"{name}: cached = {t.cache_hit_tokens_est} (want {want_cached})")
        check(t.prompt_new_tokens + t.cache_hit_tokens_est == t.prompt_total_est,
              f"{name}: new + cached == total "
              f"({t.prompt_new_tokens} + {t.cache_hit_tokens_est} == {t.prompt_total_est})")
        check(t.cache_hit_tokens_est <= t.prompt_total_est,
              f"{name}: cached <= total")

    print()
    if FAILS:
        print(f"{len(FAILS)} check(s) failed")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
