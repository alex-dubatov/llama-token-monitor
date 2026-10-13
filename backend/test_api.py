"""Smoke-test all API endpoints of the llama-token-monitor server."""
import json
import urllib.request

BASE = "http://127.0.0.1:8123"


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.loads(r.read())


ok = True
def check(name, cond, extra=""):
    global ok
    status = "PASS" if cond else "FAIL"
    if not cond:
        ok = False
    print(f"[{status}] {name} {extra}")

# health
h = get("/api/health")
check("health", h.get("ok") is True)

# status
s = get("/api/status")
check("status.tasks>0", s["db_tasks"] > 0, f"db_tasks={s['db_tasks']} models={s['db_models']}")

# summary
d = get("/api/summary?hours=24")
t = d["tokens"]
check("summary.requests>0", d["requests"] > 0, f"requests={d['requests']}")
check("summary.tokens complete", t["prompt_total"] > 0 and t["generated"] > 0,
      f"total={t['prompt_total']} new={t['prompt_new']} cached={t['prompt_cached']} gen={t['generated']}")
check("summary.speeds", d["speeds"]["prefill_tps"] and d["speeds"]["gen_tps"],
      f"prefill={d['speeds']['prefill_tps']} gen={d['speeds']['gen_tps']}")
check("summary.by_model", len(d["by_model"]) >= 1, f"models_in_24h={len(d['by_model'])}")
check("summary.cache_hit_rate 0..1", 0 <= d["cache_hit_rate"] <= 1, f"={d['cache_hit_rate']}")

# all time (hours=0) — state-independent by_model/model-filter checks:
# the box may have run a single model over the last 24 h, so derive the
# model to filter from the all-time breakdown instead of hardcoding one.
d_all = get("/api/summary?hours=0")
check("summary.hours=0 (all time)", d_all["requests"] >= d["requests"] and len(d_all["by_model"]) >= 2,
      f"requests={d_all['requests']} models={len(d_all['by_model'])}")
model_pick = max(d_all["by_model"], key=lambda m: m["requests"])["model"]
d2 = get(f"/api/summary?hours=0&model={model_pick}")
check("summary.model filter", d2["model"] == model_pick and d2["requests"] > 0,
      f"model={model_pick} requests={d2['requests']}")

# timeseries
ts = get("/api/timeseries?hours=1&interval=60")
pts = ts["points"]
check("timeseries.points", len(pts) > 0, f"points={len(pts)}")
nonzero = [p for p in pts if p["requests"] > 0]
check("timeseries.nonzero buckets", len(nonzero) > 0, f"nonzero={len(nonzero)}")
if nonzero:
    p = nonzero[0]
    check("timeseries.bucket fields",
          p["prompt_new"] > 0 and (p["gen_tps_live"] is not None or p["gen_tps"] is not None),
          f"req={p['requests']} prefill={p['prefill_tps']} live={p['gen_tps_live']}")

# tasks
tk = get("/api/tasks?hours=24&limit=5")
check("tasks.list", len(tk) == 5, f"n={len(tk)}")
if tk:
    r = tk[0]
    check("task.fields", r["first_ts"] > 0 and r["completed"] in (0, 1) and r["model"],
          f"task={r['task']} model={r['model']} completed={r['completed']} "
          f"p_new={r['prompt_new_tokens']} gen={r['gen_tokens']} hit={r['cache_hit_ratio']}")

# model events
me = get("/api/model-events?hours=72")
check("model-events.list", len(me) > 0, f"n={len(me)} kinds={sorted({e['kind'] for e in me})}")

# cache events
ce = get("/api/cache-events?hours=72")
check("cache-events.list", isinstance(ce, list), f"n={len(ce)} kinds={sorted({e['kind'] for e in ce})}")

# errors
er = get("/api/errors?hours=72")
check("errors.list", isinstance(er, list), f"n={len(er)}")

# models known
mk = get("/api/models-known")
check("models-known", isinstance(mk, list) and len(mk) >= 2, f"{mk}")

# live models
lm = get("/api/live-models")
if isinstance(lm, list):
    loaded = [m["id"] for m in lm if m.get("status") == "loaded"]
    check("live-models", len(lm) > 0, f"total={len(lm)} loaded={loaded}")
else:
    check("live-models", "error" in lm, str(lm)[:100])

print()
print("ALL PASS" if ok else "SOME FAILED")
