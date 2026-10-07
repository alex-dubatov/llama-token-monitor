"""Quick validation of the parser against a real journalctl dump."""
import sys
from llama_log_parser import LlamaLogParser

with open(sys.argv[1]) as f:
    lines = f.readlines()

p = LlamaLogParser()
res = p.feed(iter(lines))

print(f"lines={res.lines} parsed={res.parsed} unparsed={res.unparsed}")
print(f"tasks={len(res.tasks)} gen_samples={len(res.gen_samples)}")
print(f"model_events={len(res.model_events)} cache_events={len(res.cache_events)}")
print(f"swap={len(res.swap_events)} failures={len(res.start_failures)} exits={len(res.process_exits)} errors={len(res.errors)}")

# task aggregates
from collections import Counter
models = Counter(t.model for t in res.tasks)
print("tasks by model:", dict(models))

comp = [t for t in res.tasks if t.completed]
print(f"completed tasks: {len(comp)}")
prompt_new = sum(t.prompt_new_tokens for t in comp)
prompt_tot = sum(t.prompt_total_est for t in comp)
gen = sum(t.gen_tokens for t in comp)
pm = sum(t.prompt_ms for t in comp)
gm = sum(t.gen_ms for t in comp)
cached = sum(t.cache_hit_tokens_est for t in comp)
print(f"prompt_new={prompt_new} prompt_total={prompt_tot} cached~={cached}")
print(f"generated={gen}")
if pm: print(f"prefill avg = {prompt_new*1000/pm:.1f} t/s over {pm/1000:.1f}s")
if gm: print(f"gen avg = {gen*1000/gm:.1f} t/s over {gm/1000:.1f}s")

with_hit = [t for t in comp if t.cache_hit_ratio is not None]
print(f"tasks with LCP hit info: {len(with_hit)}")
for t in sorted(with_hit, key=lambda x: -(x.cache_hit_ratio or 0))[:8]:
    print(f"  task={t.task} model={t.model} f_sim={t.cache_hit_ratio:.3f} "
          f"prompt_new={t.prompt_new_tokens} total_est={t.prompt_total_est} "
          f"prompt_tps={t.prompt_tps:.0f} gen={t.gen_tokens}")

zero_hit = [t for t in comp if t.cache_hit_ratio == 0]
print(f"tasks with f_sim=0: {len(zero_hit)}")

# check a few big prefills
for t in sorted(comp, key=lambda x: -x.prompt_new_tokens)[:5]:
    print(f"  big: task={t.task} prompt_new={t.prompt_new_tokens} tps={t.prompt_tps:.0f} "
          f"gen={t.gen_tokens} gen_tps={t.gen_tps:.1f} draft_acc={t.draft_acceptance}")

# sanity: prompt_new should almost always be <= prompt_total_est
bad = [t for t in comp if t.prompt_total_est and t.prompt_new_tokens > t.prompt_total_est * 1.01]
print(f"sanity violations (new > total): {len(bad)}")

# min/max ts
import datetime
print("range:", datetime.datetime.fromtimestamp(res.min_ts/1000), "->",
      datetime.datetime.fromtimestamp(res.max_ts/1000))
