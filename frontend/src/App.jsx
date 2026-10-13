import { useEffect, useMemo, useState, useCallback } from "react";
import { api } from "./api";
import { AreaChart, BarChart } from "./Chart";
import { fmtTok, fmtTokExact, fmtTps, fmtPct, fmtTime, fmtDur } from "./format";
import "./styles.css";

const HOURS_OPTS = [1, 6, 24, 72, 168, 240, 336, 504, 672, 744, 0];

function windowLabel(h) {
  if (h === 0) return "all time";
  if (h >= 24) return `${h / 24}d`;
  return `${h}h`;
}

// Bucket size for the charts: 1 min for a day, 5 min for a week, 1 h for
// anything longer (keeps the SVG chart to a few hundred points).
function intervalFor(hours) {
  if (hours === 0 || hours > 168) return 3600;
  if (hours > 24) return 300;
  return 60;
}

function Stat({ label, value, sub, accent }) {
  return (
    <div className={`stat ${accent ? "accent-" + accent : ""}`}>
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      {sub ? <div className="stat-sub">{sub}</div> : null}
    </div>
  );
}

export default function App() {
  // deep link: /?hours=744&model=... — hours must be one of HOURS_OPTS
  const [init] = useState(() => {
    const p = new URLSearchParams(window.location.search);
    const h = Number(p.get("hours"));
    return {
      hours: HOURS_OPTS.includes(h) ? h : 24,
      model: p.get("model") || "",
    };
  });
  const [hours, setHours] = useState(init.hours);
  const [model, setModel] = useState(init.model);
  const [models, setModels] = useState([]);
  const [data, setData] = useState(null);
  const [ts, setTs] = useState(null);
  const [status, setStatus] = useState(null);
  const [live, setLive] = useState(null);
  const [events, setEvents] = useState([]);
  const [refresh, setRefresh] = useState(15);
  const [last, setLast] = useState(null);
  const [err, setErr] = useState("");

  const load = useCallback(async () => {
    try {
      const q = new URLSearchParams({ hours });
      if (model) q.set("model", model);
      const [d, t, st, lm, ev] = await Promise.all([
        api.summary(hours, model),
        api.timeseries(hours, intervalFor(hours), model),
        api.status(),
        api.liveModels().catch(() => null),
        api.modelEvents(72),
      ]);
      setData(d);
      setTs(t);
      setStatus(st);
      setLive(lm);
      setEvents(ev.slice(0, 40));
      setLast(Date.now());
      setErr("");
    } catch (e) {
      setErr(String(e.message || e));
    }
  }, [hours, model]);

  useEffect(() => {
    load();
    api.modelsKnown().then(setModels).catch(() => {});
  }, [load]);

  useEffect(() => {
    if (!refresh) return;
    const id = setInterval(load, refresh * 1000);
    return () => clearInterval(id);
  }, [load, refresh]);

  // derived chart data
  const chart = useMemo(() => {
    if (!ts) return null;
    const pts = ts.points;
    const xs = pts.map((p) => p.ts);
    return {
      xs,
      tok: [
        { name: "cached", color: "#2ea6a6", values: pts.map((p) => p.prompt_cached) },
        { name: "new", color: "#4f8cff", values: pts.map((p) => p.prompt_new) },
        { name: "generated", color: "#c084fc", values: pts.map((p) => p.generated) },
      ],
      req: { xs, values: pts.map((p) => p.requests) },
      gen: [
        { name: "throughput t/s (wall)", color: "#c084fc", values: pts.map((p) => p.gen_tps_wall ?? 0) },
        { name: "per-req t/s (final)", color: "#8b5cf6", values: pts.map((p) => p.gen_tps ?? 0) },
        { name: "live t/s (per slot)", color: "#2ea66b", values: pts.map((p) => p.gen_tps_live ?? 0) },
      ],
      prefill: [{ name: "prefill t/s", color: "#4f8cff", values: pts.map((p) => p.prefill_tps ?? 0) }],
    };
  }, [ts]);

  const s = data || {};
  const tk = s.tokens || {};
  const spd = s.speeds || {};

  return (
    <div className="app">
      <header className="top">
        <div className="brand">
          <span className="logo">◧</span>
          <div>
            <h1>llama token monitor</h1>
            <div className="sub">llama.cpp / llama-swap · token &amp; KV-cache usage</div>
          </div>
        </div>
        <div className="controls">
          <select className="window" value={hours} onChange={(e) => setHours(Number(e.target.value))} title="time window">
            {HOURS_OPTS.map((h) => (
              <option key={h} value={h}>{windowLabel(h)}</option>
            ))}
          </select>
          <select value={model} onChange={(e) => setModel(e.target.value)}>
            <option value="">all models</option>
            {models.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
          <div className="seg">
            <span className="seg-lab">auto</span>
            {[5, 15, 60, 0].map((r) => (
              <button key={r} className={refresh === r ? "on" : ""} onClick={() => setRefresh(r)}>
                {r === 0 ? "off" : `${r}s`}
              </button>
            ))}
          </div>
        </div>
      </header>

      <div className="statusbar">
        <span className={`dot ${status?.collector_alive ? "ok" : "bad"}`} />
        collector {status?.collector_alive ? "live" : "down"}
        {status?.collector_heartbeat_age_s != null && ` · hb ${status.collector_heartbeat_age_s}s ago`}
        <span className="sep">·</span> db: {status?.db_tasks ?? "–"} requests, {status?.db_models ?? "–"} models
        <span className="sep">·</span>
        {live && Array.isArray(live)
          ? `live: ${live.filter((m) => m.status === "loaded").map((m) => m.id).join(", ") || "none loaded"}`
          : "live: n/a"}
        <span className="last">updated {last ? new Date(last).toLocaleTimeString("en-GB", { hour12: false }) : "–"}</span>
      </div>

      {err && <div className="error">backend error: {err}</div>}

      <section className="cards">
        <Stat label="Requests" value={fmtTokExact(s.requests)} sub={`${fmtTokExact(s.completed)} completed${s.truncated ? ` · ${s.truncated} truncated` : ""}`} />
        <Stat label="Prompt total" value={fmtTok(tk.prompt_total)} sub="input context (incl. cache)" accent="blue" />
        <Stat label="Prompt new" value={fmtTok(tk.prompt_new)} sub="re-prefilled (cache miss)" accent="blue" />
        <Stat label="From cache" value={fmtTok(tk.prompt_cached)} sub={`hit rate ${fmtPct(s.cache_hit_rate)}`} accent="teal" />
        <Stat label="Generated" value={fmtTok(tk.generated)} sub="output tokens" accent="purple" />
        <Stat label="Throughput" value={fmtTps(spd.gen_tps_wall)}
          sub={spd.gen_tps != null ? `per-req avg ${fmtTps(spd.gen_tps)}` : "tokens / s (wall)"}
          accent="purple" />
        <Stat label="Concurrency" value={s.concurrency?.peak ?? "–"}
          sub={s.concurrency ? `slots · busy ${fmtDur(s.concurrency.busy_time_s * 1000)}` : "peak parallel tasks"} />
      </section>

      <section className="grid">
        <div className="panel span2">
          <div className="panel-h">
            <h2>Token flow</h2>
            <div className="legend">
              <span><i style={{ background: "#2ea66b" }} />cached</span>
              <span><i style={{ background: "#4f8cff" }} />new (miss)</span>
              <span><i style={{ background: "#c084fc" }} />generated</span>
            </div>
          </div>
          {chart ? <AreaChart xs={chart.xs} series={chart.tok} stacked height={190} yFmt={fmtTok} /> : <div className="chart-empty">loading…</div>}
        </div>

        <div className="panel">
          <div className="panel-h"><h2>Requests / min</h2></div>
          {chart ? <BarChart xs={chart.xs} values={chart.req.values} yFmt={(v) => Math.round(v)} /> : <div className="chart-empty">loading…</div>}
        </div>

        <div className="panel">
          <div className="panel-h">
            <h2>Generation speed</h2>
            <div className="legend">
              <span><i style={{ background: "#c084fc" }} />throughput (wall, slots merged)</span>
              <span><i style={{ background: "#8b5cf6" }} />per-request final</span>
              <span><i style={{ background: "#2ea66b" }} />live per-slot</span>
            </div>
          </div>
          {chart ? <AreaChart xs={chart.xs} series={chart.gen} height={130} yFmt={(v) => v.toFixed(0)} /> : <div className="chart-empty">loading…</div>}
        </div>

        <div className="panel">
          <div className="panel-h"><h2>Prefill speed</h2></div>
          {chart ? <AreaChart xs={chart.xs} series={chart.prefill} height={130} yFmt={(v) => v.toFixed(0)} /> : <div className="chart-empty">loading…</div>}
        </div>

        <div className="panel span2">
          <div className="panel-h"><h2>By model</h2></div>
          {s.by_model?.length ? (
            <table className="tbl">
              <thead>
                <tr>
                  <th>model</th><th className="r">requests</th><th className="r">prompt total</th>
                  <th className="r">new</th><th className="r">cached</th><th className="r">generated</th>
                  <th className="r">prefill</th><th className="r">gen (wall)</th><th>last</th>
                </tr>
              </thead>
              <tbody>
                {s.by_model.map((m) => {
                  const ps = m.prompt_ms_sum / 1000;
                  const gs = m.gen_ms_sum / 1000;
                  const cached = (m.prompt_cached || 0);
                  return (
                    <tr key={m.model}>
                      <td className="mono">{m.model}</td>
                      <td className="r">{fmtTokExact(m.requests)}</td>
                      <td className="r">{fmtTok(m.prompt_total)}</td>
                      <td className="r">{fmtTok(m.prompt_new)}</td>
                      <td className="r">{fmtTok(cached)} <span className="muted">{m.prompt_total ? fmtPct(cached / m.prompt_total) : ""}</span></td>
                      <td className="r">{fmtTok(m.generated)}</td>
                      <td className="r">{ps ? (m.prompt_new / ps).toFixed(0) + " t/s" : "–"}</td>
                      <td className="r">{m.gen_tps_wall != null ? m.gen_tps_wall.toFixed(1) + " t/s" : (gs ? (m.generated / gs).toFixed(1) + " t/s" : "–")}</td>
                      <td>{m.last_ts ? fmtDur(Date.now() - m.last_ts) + " ago" : "–"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          ) : <div className="chart-empty">no models in window</div>}
        </div>

        <div className="panel span2">
          <div className="panel-h"><h2>Model lifecycle (72h)</h2></div>
          <div className="events">
            {events.map((e, i) => (
              <div key={i} className={`ev ev-${e.kind}`}>
                <span className="ev-t">{fmtTime(e.ts)}</span>
                <span className="ev-kind">{e.kind}</span>
                <span className="ev-model mono">{e.model}</span>
                <span className="ev-note">{e.kind === "stop" && e.ttl_s ? `ttl ${e.ttl_s}s` : e.note || ""}</span>
              </div>
            ))}
            {!events.length && <div className="chart-empty">no events</div>}
          </div>
        </div>
      </section>

      <footer className="foot">
        data from <span className="mono">journalctl -u llama-swap</span> · stored forever in the monitor DB · window {windowLabel(hours)}
        {s.range?.from ? ` · span ${fmtDur(s.range.to - s.range.from)}` : ""}
      </footer>
    </div>
  );
}
