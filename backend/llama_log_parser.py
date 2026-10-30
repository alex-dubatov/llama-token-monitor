"""Parser for llama-swap / llama-server journalctl log lines.

Input lines: `journalctl -u llama-swap -o short-iso`, i.e.
  2026-10-06T14:44:45+03:00 Alex-U llama-swap[2412]: <payload>

Payloads are either
  * a llama-swap line:  "[LEVEL] message"
  * a llama.cpp line:   "S.MM.mmm.uuu L component  message" (slot clock prefix)

Meanings are verified against llama.cpp source (tools/server/server-context.cpp,
server-task.cpp) of THIS build:
  * "prompt eval time = X ms / N tokens"  -> N = stats.n_prompt_processed:
    tokens actually pushed through prompt processing, i.e. the NEW tail.
    If a slot already held a matching prefix (LCP), the cached part is NOT
    re-processed, so N is small on a cache hit.
  * "eval time = X ms / N tokens"         -> N = stats.n_gen: TOTAL tokens
    generated for the task. The block (prompt eval / eval / total / graphs /
    draft) is printed once, at task completion.
  * "total time = X ms / N tokens"        -> N = prompt_processed + generated.
  * "selected slot by LCP similarity, f_sim_best = F"
    -> F = lcp_length / task_tokens: the fraction of the request's prompt that
       was already present in some slot's KV cache (the per-request cache hit).
    Printed only when the client did not pin a slot.
  * "n_gen = N, tg = T t/s, tg_3s = W t/s"
    -> live generation telemetry, printed >= every 3s while N >= 100.
       N is cumulative within the task; W is the 3-second window speed.
  * "prompt processing, n_tokens = N, progress = P, t = T s / S t/s"
    -> live prefill telemetry; N = stats.n_prompt_processed (NEW tokens processed
       so far); P = prompt.n_tokens() / task.n_tokens(), and prompt.n_tokens()
       is (n_past + processed) — it INCLUDES the cached prefix. So the total
       prompt is (n_past + N) / P, NOT N / P: with a cache hit the naive
       N / P deflates the total by the cache-hit fraction (it collapses to ~N).
       Only printed while the prefill has already run >= 3 s, and P comes with
       two decimals (0.99 is not 1.00), so this is a fallback signal only.
  * "release: id S | task N | stop processing: n_tokens = L, truncated = K"
    -> L = slot.prompt.n_tokens() at release = cached prefix + NEW tokens +
       generated tokens (generated ones are kept in the slot prompt). Hence the
       AUTHORITATIVE per-request numbers:
           prompt_total = L - n_gen
           cached       = L - n_gen - n_prompt_processed
       Cross-checked against f_sim: f_sim_best * (L - n_gen) matches
       (L - n_gen - new) to well under 1% on this rig's log.
  * "making room for prompt cache entry, removing oldest entry (size = X MiB)"
    -> an entry of the RAM prompt cache (--cache-ram) was EVICTED: that
       conversation will be fully recomputed when it returns.
  * "prompt state size X MiB exceeds cache size limit Y MiB, skipping"
    -> a prompt was too big to be cached in RAM.
  * "graphs reused = N" -> CUDA-graph compute reuse, NOT KV. Recorded, but
    must not be read as a token-cache metric.

The parser is stateful only for model attribution: llama.cpp lines carry no
model name, so the current model is tracked from llama-swap markers
("Executing start command", "Unloading model", "fast-path serving model",
"starting swap"). A new "Executing start command" for a model resets its
tasks (fresh llama-server process => task ids restart).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterator, Optional

JOURNAL = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})([+-]\d{2}:\d{2})\s+[\w.-]+\s+llama-swap\[\d+\]:\s?(.*)$"
)
SLOT_LINE = re.compile(r"^(\d+\.\d{2}\.\d{3}\.\d{3})\s+([IWEF])\s+(\S+)\s{1,2}(.*)$")
LLAMASWAP_LINE = re.compile(r"^\[(\w+)\]\s?(.*)$", re.S)

# ---- llama-swap markers ----------------------------------------------------
RE_EXECUTE = re.compile(
    r"^<([\w.][\w.\-]*)>\s+Executing start command:\s*(\S+)\s+(.*?)(?:,\s+env:\s*)?(.*)$"
)
RE_UNLOAD = re.compile(r"^<([\w.][\w.\-]*)>\s+Unloading model, TTL of (\d+)s reached")
RE_SWAP = re.compile(r"^group: starting swap for model ([\w.\-]+), evicting \[([^\]]*)\]")
RE_FASTPATH = re.compile(r"^group: fast-path serving model ([\w.\-]+) \(already ready\)")
RE_START_FAILED = re.compile(r"^group: starting ([\w.\-]+) failed: (.*)$")
RE_PROC_EXIT = re.compile(r"^<([\w.][\w.\-]*)>\s+process exited: code=(\d+), err=(.*)$")

# ---- llama.cpp messages (verified against this build's source) --------------
RE_PROMPT_EVAL = re.compile(
    r"print_timing: id\s+(\d+) \| task (-?\d+) \| prompt eval time =\s+(\d+\.\d+) ms\s*/\s*(\d+)\s+tokens"
)
RE_EVAL_TIME = re.compile(
    r"print_timing: id\s+(\d+) \| task (-?\d+) \| {4,}(?<!prompt )eval time =\s+(\d+\.\d+) ms\s*/\s*(\d+)\s+tokens"
)
RE_TOTAL_TIME = re.compile(
    r"print_timing: id\s+(\d+) \| task (-?\d+) \| \s*total time =\s+(\d+\.\d+) ms\s*/\s*(\d+)\s+tokens"
)
RE_GRAPHS = re.compile(
    r"print_timing: id\s+(\d+) \| task (-?\d+) \| \s*graphs reused =\s+(\d+)"
)
RE_DRAFT = re.compile(
    r"print_timing: id\s+(\d+) \| task (-?\d+) \| draft acceptance = ([\d.]+) "
    r"\(\s*(\d+) accepted /\s*(\d+) generated\), mean len =\s*([\d.]+)"
)
RE_NGEN = re.compile(
    r"print_timing: id\s+(\d+) \| task (-?\d+) \| n_gen =\s*(\d+), tg =\s+([\d.]+) t/s, "
    r"tg_3s =\s+([\d.]+) t/s"
)
RE_PROMPT_PROGRESS = re.compile(
    r"print_timing: id\s+(\d+) \| task (-?\d+) \| prompt processing, n_tokens =\s*(\d+), "
    r"progress = ([\d.]+), t =\s+([\d.]+) s / ([\d.]+) tokens per second"
)
RE_SLOT_RELEASE = re.compile(
    r"^release: id\s+(\d+) \| task (-?\d+) \| stop processing: n_tokens = (\d+), truncated = (\d+)"
)
RE_SLOT_LAUNCH = re.compile(
    r"^launch_slot_: id\s+(\d+) \| task (-?\d+) \| processing task, is_child = (\d+)"
)
RE_SLOT_SELECT_LCP = re.compile(
    r"^get_availabl: id\s+(\d+) \| task -1 \| selected slot by LCP similarity, "
    r"f_sim_best = ([\d.]+) \(> ([\d.]+) thold\), f_keep = ([\d.]+)"
)
RE_SLOT_SELECT_LRU = re.compile(
    r"^get_availabl: id\s+(\d+) \| task -1 \| selected slot by LRU, t_last = (-?\d+)"
)
RE_LOAD_INIT = re.compile(
    r"load_model: initializing, n_slots = (\d+), n_ctx_slot = (\d+), kv_unified = '(\w+)'"
)
RE_LOAD_FILE = re.compile(r"load_model: loading model '([^']+)'")
RE_LOAD_MM = re.compile(r"load_model: loaded multimodal model, '([^']+)'")
RE_MODEL_LOADED = re.compile(r"llama_server: model loaded")
RE_ALLOC_EVICT = re.compile(
    r"alloc:\s+- making room for prompt cache entry, removing oldest entry \(size = ([\d.]+) MiB\)"
)
RE_ALLOC_SKIP = re.compile(
    r"alloc:\s+- prompt state size ([\d.]+) MiB exceeds cache size limit ([\d.]+) MiB, skipping"
)
RE_SEND_ERROR = re.compile(r"send_error: task id = (-?\d+), error: (.*)$")
RE_FLAG = re.compile(r"^--\w[\w-]*$")


def _ts_ms(raw: str, offset: str = "") -> int:
    """Journal timestamp -> epoch ms.

    ``raw`` is the naive date-time part of a ``short-iso`` line; ``offset``
    is its timezone suffix (e.g. ``+03:00``). The offset MUST be applied —
    dropping it treats local time as UTC and shifts every stored timestamp
    by the local offset (here +3 h). A missing/empty offset degrades to
    UTC (journalctl only omits it when the system itself is on UTC).
    """
    try:
        dt = datetime.fromisoformat(raw + offset)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


@dataclass
class Task:
    """One llama.cpp task = one request (one /v1/chat/completions)."""
    task: int
    model: Optional[str] = None
    process_start_ts: int = 0        # identifies which llama-server process made it
    slot: Optional[int] = None
    first_ts: int = 0
    last_ts: int = 0
    completed: bool = False
    # prompt (prefill)
    prompt_new_tokens: int = 0        # actually processed (cached prefix skipped)
    prompt_total_est: int = 0         # FULL prompt = cached + new (see refresh_totals)
    prompt_ms: float = 0.0
    prompt_tps: float = 0.0
    prompt_samples: int = 0
    prompt_max_tps: float = 0.0
    # generation
    gen_tokens: int = 0               # from final "eval time / N tokens"
    gen_ms: float = 0.0
    gen_tps: float = 0.0              # final average
    tg3s_last: float = 0.0            # last 3s-window speed
    total_ms: float = 0.0
    total_tokens: int = 0
    # cache
    cache_hit_ratio: Optional[float] = None   # f_sim_best: prompt fraction in KV
    # draft / specul. decoding
    draft_acceptance: Optional[float] = None
    draft_accepted: int = 0
    draft_generated: int = 0
    draft_mean_len: Optional[float] = None
    graphs_reused: int = 0
    # end state
    truncated: int = 0
    release_total_tokens: int = 0

    @property
    def cache_hit_tokens_est(self) -> int:
        """Prompt tokens skipped because already in the slot's KV cache.

        = prompt_total_est - prompt_new_tokens, so by construction
        prompt_new_tokens + cache_hit_tokens_est == prompt_total_est (this is
        exactly how llama.cpp counts it: `prompt_tokens_total` excludes cached
        tokens, `prompt_tokens_cached_total` is the cached part).
        """
        return max(0, self.prompt_total_est - self.prompt_new_tokens)

    # f_sim_best is logged with 3 decimals, so 1/(1-f) explodes past this cap
    F_SIM_CAP = 0.999

    def refresh_totals(self) -> None:
        """Recompute prompt_total_est = full prompt (cached + new).

        Priority of sources, most authoritative first:

        1. release line: total = n_tokens_at_release - n_gen. That line carries
           slot.prompt.n_tokens(), which is cached_prefix + new + generated.
        2. f_sim_best (LCP ratio): total = new / (1 - f_sim). Only for tasks
           whose release line is missing (aborted / process killed).
        3. no cache signal at all: total = new (nothing was cached).

        The old `processed / progress` estimate is NOT used: progress already
        counts the cached prefix, so that formula silently deflates the total to
        ~new tokens on every cache hit.
        """
        new = self.prompt_new_tokens
        if new <= 0:
            return
        total = 0
        if self.release_total_tokens > 0:
            total = self.release_total_tokens - self.gen_tokens
        elif self.cache_hit_ratio:
            f = min(float(self.cache_hit_ratio), self.F_SIM_CAP)
            if f > 0:
                total = int(round(new / (1.0 - f)))
        self.prompt_total_est = max(new, total)

    def to_row(self) -> dict:
        return {
            "task": self.task, "model": self.model,
            "process_start_ts": self.process_start_ts,
            "slot": self.slot, "first_ts": self.first_ts, "last_ts": self.last_ts,
            "completed": 1 if self.completed else 0,
            "prompt_new_tokens": self.prompt_new_tokens,
            "prompt_total_est": self.prompt_total_est,
            "prompt_ms": self.prompt_ms, "prompt_tps": self.prompt_tps,
            "prompt_max_tps": self.prompt_max_tps,
            "prompt_samples": self.prompt_samples,
            "gen_tokens": self.gen_tokens, "gen_ms": self.gen_ms,
            "gen_tps": self.gen_tps, "tg3s_last": self.tg3s_last,
            "total_ms": self.total_ms, "total_tokens": self.total_tokens,
            "cache_hit_ratio": self.cache_hit_ratio,
            "cache_hit_tokens_est": self.cache_hit_tokens_est,
            "draft_acceptance": self.draft_acceptance,
            "draft_accepted": self.draft_accepted,
            "draft_generated": self.draft_generated,
            "draft_mean_len": self.draft_mean_len,
            "graphs_reused": self.graphs_reused,
            "truncated": self.truncated,
            "release_total_tokens": self.release_total_tokens,
        }


@dataclass
class ParseResult:
    tasks: list[Task] = field(default_factory=list)
    touched: list[int] = field(default_factory=list)   # task ids seen in this batch
    _touched_set: set = field(default_factory=set, repr=False)
    gen_samples: list[dict] = field(default_factory=list)   # live tg/tg3s lines
    model_events: list[dict] = field(default_factory=list)  # start/stop/load
    cache_events: list[dict] = field(default_factory=list)  # RAM prompt-cache
    swap_events: list[dict] = field(default_factory=list)
    start_failures: list[dict] = field(default_factory=list)
    process_exits: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    lines: int = 0
    parsed: int = 0
    unparsed: int = 0
    min_ts: int = 0
    max_ts: int = 0


class LlamaLogParser:
    """Feed it journalctl lines for the llama-swap unit (all models/processes).

    Tasks are keyed by full identity (model, process_start_ts, task_id):
    llama.cpp task ids restart at 0 for each new llama-server process, and
    several models have run on this machine, so raw id is NOT unique across
    the log. A new "Executing start command" switches the active
    (model, process_start_ts) context; already-seen tasks are kept so their
    state can be flushed in later batches even after a model swap.
    """

    def __init__(self) -> None:
        self._tasks: dict[tuple, Task] = {}
        # LCP selection lines carry task=-1; the real task id arrives on the
        # following launch_slot_ line of the same slot. Pending until consumed.
        self._pending_lcp: dict[int, float] = {}
        self.model: Optional[str] = None
        self.process_start_ts: int = 0

    def _key(self, task_id: int) -> tuple:
        return (self.model, self.process_start_ts, task_id)

    def reset(self, model: str, ts_ms: int) -> None:
        # New llama-server process: task ids restart. Do NOT clear _tasks —
        # earlier tasks may still need to be flushed by a later batch.
        self._pending_lcp.clear()
        self.model = model
        self.process_start_ts = ts_ms
        # Safety valve: bound memory on long-running follow. Drop finished
        # tasks whose last activity is well in the past (already flushed).
        if len(self._tasks) > 50000:
            cutoff = ts_ms - 6 * 3600 * 1000
            for k in [k for k, t in self._tasks.items()
                      if t.last_ts and t.last_ts < cutoff and t.completed]:
                del self._tasks[k]

    def feed(self, lines: Iterator[str]) -> ParseResult:
        res = ParseResult()
        for raw in lines:
            line = raw.rstrip("\n")
            if not line:
                continue
            res.lines += 1
            m = JOURNAL.match(line)
            if not m:
                res.unparsed += 1
                continue
            ts_ms = _ts_ms(m.group(1), m.group(2))
            if not ts_ms:
                res.unparsed += 1
                continue
            payload = m.group(3)
            res.min_ts = ts_ms if res.min_ts == 0 else min(res.min_ts, ts_ms)
            res.max_ts = max(res.max_ts, ts_ms)

            if payload.startswith("["):
                self._consume_llamaswap(payload, ts_ms, res)
                continue

            sm = SLOT_LINE.match(payload)
            if not sm:
                res.unparsed += 1
                continue
            component, msg = sm.group(3), sm.group(4).strip()
            self._consume_slot(component, msg, ts_ms, res)
            res.parsed += 1
        # final state of every task touched in this batch
        if res.touched:
            res.tasks = [self._tasks[k] for k in res.touched if k in self._tasks]
        return res

    # ------------------------------------------------------------- helpers
    def _task(self, res: ParseResult, task_id: int, ts_ms: int, slot: int) -> Task:
        key = self._key(task_id)
        t = self._tasks.get(key)
        if t is None:
            t = Task(task=task_id, model=self.model,
                     process_start_ts=self.process_start_ts,
                     first_ts=ts_ms, last_ts=ts_ms)
            self._tasks[key] = t
        t.slot = slot
        t.last_ts = max(t.last_ts, ts_ms)
        if self.model and not t.model:
            t.model = self.model
        if key not in res._touched_set:
            res._touched_set.add(key)
            res.touched.append(key)
        return t

    # ------------------------------------------------- llama-swap lines
    def _consume_llamaswap(self, payload: str, ts_ms: int, res: ParseResult) -> None:
        m = LLAMASWAP_LINE.match(payload)
        message = m.group(2) if m else payload

        m = RE_EXECUTE.match(message)
        if m:
            model = m.group(1)
            self.reset(model, ts_ms)
            res.model_events.append({
                "model": model, "ts": ts_ms, "kind": "start",
                "args": _parse_args(m.group(3)), "env": m.group(4),
            })
            return
        m = RE_UNLOAD.match(message)
        if m:
            res.model_events.append({
                "model": m.group(1), "ts": ts_ms, "kind": "stop",
                "reason": "ttl", "ttl_s": int(m.group(2)),
            })
            if self.model == m.group(1):
                # process goes away; task ids were its. Keep stored tasks
                # (they are flushed from res.tasks of the batch that saw them)
                # but stop attributing new lines to the dead process.
                self.model = None
            return
        m = RE_SWAP.match(message)
        if m:
            res.swap_events.append({
                "model": m.group(1), "ts": ts_ms,
                "evicted": [x.strip() for x in m.group(2).split(",") if x.strip()],
            })
            return
        m = RE_FASTPATH.match(message)
        if m:
            self.model = m.group(1)  # re-anchor attribution
            return
        m = RE_START_FAILED.match(message)
        if m:
            res.start_failures.append({"model": m.group(1), "ts": ts_ms, "reason": m.group(2)})
            return
        m = RE_PROC_EXIT.match(message)
        if m:
            res.process_exits.append({
                "model": m.group(1), "ts": ts_ms,
                "code": int(m.group(2)), "err": m.group(3),
            })
            if self.model == m.group(1):
                self.model = None
            return
        # [INFO] Request lines, [DEBUG] Capture etc. — not needed for metrics

    # ------------------------------------------------- llama.cpp lines
    def _consume_slot(self, component: str, msg: str, ts_ms: int, res: ParseResult) -> None:
        m = RE_SLOT_SELECT_LCP.match(msg)
        if m:
            # pending: the real task id arrives on the following launch_slot_
            self._pending_lcp[int(m.group(1))] = float(m.group(2))
            return
        m = RE_SLOT_SELECT_LRU.match(msg)
        if m:
            # no LCP match was found at all -> zero cached prompt tokens
            self._pending_lcp[int(m.group(1))] = 0.0
            return
        m = RE_SLOT_LAUNCH.match(msg)
        if m:
            slot = int(m.group(1))
            t = self._task(res, int(m.group(2)), ts_ms, slot)
            if slot in self._pending_lcp:
                t.cache_hit_ratio = self._pending_lcp.pop(slot)
            return
        m = RE_PROMPT_PROGRESS.match(msg)
        if m:
            t = self._task(res, int(m.group(2)), ts_ms, int(m.group(1)))
            t.prompt_samples += 1
            t.prompt_max_tps = max(t.prompt_max_tps, float(m.group(6)))
            # NOT used for the prompt total: `progress` counts the cached prefix
            # too, so processed/progress under-reports the prompt (see module
            # docstring). The release line gives the exact size instead.
            return
        m = RE_PROMPT_EVAL.match(msg)
        if m:
            t = self._task(res, int(m.group(2)), ts_ms, int(m.group(1)))
            t.completed = True  # the final block is printed at task end
            t.prompt_new_tokens = int(m.group(4))
            t.prompt_ms = float(m.group(3))
            if t.prompt_new_tokens:
                t.prompt_tps = t.prompt_new_tokens * 1000.0 / t.prompt_ms
            t.refresh_totals()
            t.last_ts = ts_ms
            return
        m = RE_EVAL_TIME.match(msg)
        if m:
            t = self._task(res, int(m.group(2)), ts_ms, int(m.group(1)))
            t.completed = True
            t.gen_tokens = int(m.group(4))
            t.gen_ms = float(m.group(3))
            if t.gen_tokens:
                t.gen_tps = t.gen_tokens * 1000.0 / t.gen_ms
            t.refresh_totals()
            t.last_ts = ts_ms
            return
        m = RE_TOTAL_TIME.match(msg)
        if m:
            t = self._task(res, int(m.group(2)), ts_ms, int(m.group(1)))
            t.completed = True
            t.total_ms = float(m.group(3))
            t.total_tokens = int(m.group(4))
            t.last_ts = ts_ms
            return
        m = RE_GRAPHS.match(msg)
        if m:
            t = self._task(res, int(m.group(2)), ts_ms, int(m.group(1)))
            t.graphs_reused = int(m.group(3))
            t.last_ts = ts_ms
            return
        m = RE_DRAFT.match(msg)
        if m:
            t = self._task(res, int(m.group(2)), ts_ms, int(m.group(1)))
            t.completed = True
            t.draft_acceptance = float(m.group(3))
            t.draft_accepted = int(m.group(4))
            t.draft_generated = int(m.group(5))
            t.draft_mean_len = float(m.group(6))
            t.last_ts = ts_ms
            return
        m = RE_NGEN.match(msg)
        if m:
            t = self._task(res, int(m.group(2)), ts_ms, int(m.group(1)))
            t.tg3s_last = float(m.group(5))
            t.gen_tokens = max(t.gen_tokens, int(m.group(3)))  # live lower bound
            t.last_ts = ts_ms
            res.gen_samples.append({
                "model": self.model, "task": int(m.group(2)), "slot": int(m.group(1)),
                "ts": ts_ms, "n_gen": int(m.group(3)),
                "tg": float(m.group(4)), "tg3s": float(m.group(5)),
            })
            return
        m = RE_SLOT_RELEASE.match(msg)
        if m:
            t = self._task(res, int(m.group(2)), ts_ms, int(m.group(1)))
            t.release_total_tokens = int(m.group(3))
            t.truncated = int(m.group(4))
            # slot prompt at release = cached + new + generated -> exact total
            t.refresh_totals()
            t.last_ts = ts_ms
            return

        # load / cache / error events (no task id)
        if component == "srv":
            m = RE_LOAD_INIT.match(msg)
            if m:
                res.model_events.append({
                    "model": self.model, "ts": ts_ms, "kind": "init",
                    "n_slots": int(m.group(1)), "n_ctx_slot": int(m.group(2)),
                    "kv_unified": m.group(3),
                })
                return
            m = RE_LOAD_FILE.match(msg)
            if m:
                res.model_events.append({
                    "model": self.model, "ts": ts_ms, "kind": "load_file", "file": m.group(1),
                })
                return
            m = RE_LOAD_MM.match(msg)
            if m:
                res.model_events.append({
                    "model": self.model, "ts": ts_ms, "kind": "load_mmproj", "file": m.group(1),
                })
                return
            if RE_MODEL_LOADED.match(msg):
                res.model_events.append({"model": self.model, "ts": ts_ms, "kind": "loaded"})
                return
            m = RE_SEND_ERROR.match(msg)
            if m:
                res.errors.append({
                    "model": self.model, "ts": ts_ms,
                    "task": int(m.group(1)), "message": m.group(2).strip(),
                })
                return
        m = RE_ALLOC_EVICT.match(msg)
        if m:
            res.cache_events.append({
                "model": self.model, "ts": ts_ms, "kind": "evict", "size_mib": float(m.group(1)),
            })
            return
        m = RE_ALLOC_SKIP.match(msg)
        if m:
            res.cache_events.append({
                "model": self.model, "ts": ts_ms, "kind": "skip",
                "state_mib": float(m.group(1)), "limit_mib": float(m.group(2)),
            })
            return
        # anything else (health, CORS, hparams, ...): not a metric


def _parse_args(cmd: str) -> dict:
    """`--flag value` -> {"flag": "value"}; boolean flags -> True."""
    tokens = cmd.split()
    out: dict = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("--") and "=" not in tok:
            name = tok[2:]
            if i + 1 < len(tokens) and not RE_FLAG.match(tokens[i + 1]):
                out[name] = tokens[i + 1]
                i += 2
            else:
                out[name] = True
                i += 1
        else:
            i += 1
    return out
