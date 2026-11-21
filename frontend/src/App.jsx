import { useEffect, useMemo, useState, useCallback } from "react";
import { api } from "./api";
import { AreaChart, BarChart, IdleLegend } from "./Chart";
import { fmtTok, fmtTokExact, fmtTps, fmtPct, fmtTime, fmtDur } from "./format";
import "./styles.css";

const HOURS_OPTS = [1, 6, 24, 72, 168, 240, 336, 504, 672, 744, 0];
const SOURCES = [
  { id: "swap", label: "llama-swap" },
  { id: "strata", label: "strata" },
  { id: "both", label: "оба" },
];
const SOURCE_KEY = "ltm.source";
const IDLE_KEY = "ltm.idleMin";
const DEFAULT_IDLE_S = 60;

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

function IdleWindowTable({ windows, note, incomplete }) {
  return (
    <>
      {incomplete && (
        <div className="warn" title={note || ""}>
          данные неполные: в окне есть пропуски в потоке событий — простой внутри
          них неизвестен, а не ноль
        </div>
      )}
      <div className="idle-head">
        <span>начало</span>
        <span>тип</span>
        <span>интервал</span>
        <span className="r">длительность</span>
      </div>
      <div className="events idle-list">
        {(windows || []).map((w, i) => (
          <div key={i} className={`ev idle-ev ${w.kind === "nodata" ? "idle-nodata" : ""}`}>
            <span className="ev-t">{fmtTime(w.from)}</span>
            <span className="ev-kind">
              {w.kind === "nodata" ? "нет данных" : "простой"}
            </span>
            <span className="mono">
              {fmtTime(w.from)} → {fmtTime(w.to)}
            </span>
            <span className="ev-note">{fmtDur(w.seconds * 1000)}</span>
          </div>
        ))}
        {!(windows || []).length && <div className="chart-empty">нет окон простоя в этом диапазоне</div>}
      </div>
    </>
  );
}

export default function App() {
  // deep link: /?hours=744&model=...&source=strata&idle=120
  const [init] = useState(() => {
    const p = new URLSearchParams(window.location.search);
    const h = Number(p.get("hours"));
    const src = p.get("source");
    const idle = Number(p.get("idle"));
    const storedSrc = window.localStorage.getItem(SOURCE_KEY);
    const storedIdle = Number(window.localStorage.getItem(IDLE_KEY));
    return {
      hours: HOURS_OPTS.includes(h) ? h : 24,
      model: p.get("model") || "",
      source: SOURCES.some((s) => s.id === src) ? src
        : SOURCES.some((s) => s.id === storedSrc) ? storedSrc : "swap",
      idleMin: Number.isFinite(idle) && idle >= 0 ? idle
        : Number.isFinite(storedIdle) && storedIdle >= 0 ? storedIdle : DEFAULT_IDLE_S,
    };
  });
  const [hours, setHours] = useState(init.hours);
  const [model, setModel] = useState(init.model);
  const [source, setSource] = useState(init.source);
  const [idleMin, setIdleMin] = useState(init.idleMin);
  const [models, setModels] = useState([]);
  const [data, setData] = useState(null);
  const [ts, setTs] = useState(null);
  const [status, setStatus] = useState(null);
  const [live, setLive] = useState(null);
  const [events, setEvents] = useState([]);
  const [swapIdle, setSwapIdle] = useState(null);
  const [strata, setStrata] = useState(null);
  const [strataTs, setStrataTs] = useState(null);
  const [strataIdle, setStrataIdle] = useState(null);
  const [strataStatus, setStrataStatus] = useState(null);
  const [refresh, setRefresh] = useState(15);
  const [last, setLast] = useState(null);
  const [err, setErr] = useState("");

  const wantSwap = source !== "strata";
  const wantStrata = source !== "swap";

  const load = useCallback(async () => {
    try {
      const [st, lm, swap, str, strSt] = await Promise.all([
        wantSwap ? api.status() : Promise.resolve(null),
        wantSwap ? api.liveModels().catch(() => null) : Promise.resolve(null),
        wantSwap
          ? Promise.all([
              api.summary(hours, model),
              api.timeseries(hours, intervalFor(hours), model),
              api.modelEvents(72),
              api.idle(hours, idleMin).catch(() => null),
            ])
          : Promise.resolve(null),
        wantStrata
          ? Promise.all([
              api.strataSummary(hours),
              api.strataSeries(hours),
              api.strataIdle(hours, idleMin),
            ])
          : Promise.resolve(null),
        wantStrata ? api.strataStatus().catch(() => null) : Promise.resolve(null),
      ]);
      if (swap) {
        setData(swap[0]);
        setTs(swap[1]);
        setEvents(swap[2].slice(0, 40));
        setSwapIdle(swap[3]);
      }
      if (str) {
        setStrata(str[0]);
        setStrataTs(str[1]);
        setStrataIdle(str[2]);
      }
      setStatus(st);
      setLive(lm);
      setStrataStatus(strSt);
      setLast(Date.now());
      setErr("");
    } catch (e) {
      setErr(String(e.message || e));
    }
  }, [hours, model, wantSwap, wantStrata, idleMin]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    window.localStorage.setItem(SOURCE_KEY, source);
    window.localStorage.setItem(IDLE_KEY, String(idleMin));
  }, [source, idleMin]);

  useEffect(() => {
    api.modelsKnown().then(setModels).catch(() => {});
  }, []);

  useEffect(() => {
    if (!refresh) return;
    const id = setInterval(load, refresh * 1000);
    return () => clearInterval(id);
  }, [load, refresh]);

  // derived chart data (llama-swap)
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

  // derived chart data (strata)
  const strataChart = useMemo(() => {
    if (!strataTs) return null;
    const pts = strataTs.points;
    const iv = strataTs.interval_s || 60;
    const xs = pts.map((p) => p.ts);
    const pct = (v) => Math.min(100, ((v || 0) / iv) * 100);
    return {
      xs,
      occupancy: [
        { name: "1 слот", color: "#4f8cff", values: pts.map((p) => pct(p.slots_1_s)) },
        { name: "2 слота", color: "#c084fc", values: pts.map((p) => pct(p.slots_2_s)) },
      ],
      speed: [
        { name: "tok/s (wall, слоты слиты)", color: "#c084fc", values: pts.map((p) => p.tok_s ?? 0) },
        { name: "decode t/s (по запросу)", color: "#8b5cf6", values: pts.map((p) => p.decode_tps ?? 0) },
      ],
      tok: [
        { name: "cached", color: "#2ea6a6", values: pts.map((p) => p.reused_tokens) },
        { name: "new", color: "#4f8cff", values: pts.map((p) => (p.prompt_tokens || 0) - (p.reused_tokens || 0)) },
        { name: "generated", color: "#c084fc", values: pts.map((p) => p.gen_tokens) },
      ],
      req: { xs, values: pts.map((p) => p.requests) },
    };
  }, [strataTs]);

  const s = data || {};
  const tk = s.tokens || {};
  const spd = s.speeds || {};
  const st = strata || {};
  const stk = st.tokens || {};
  const sts = st.speeds || {};
  const so = st.occupancy || {};
  const idleWins = swapIdle?.windows || [];
  const strataWins = strataIdle?.windows || [];
  const idleKinds = useMemo(() => {
    const kinds = new Set();
    for (const w of [...idleWins, ...strataWins]) kinds.add(w.kind);
    return [...kinds].sort();
  }, [idleWins, strataWins]);

  return (
    <div className="app">
      <header className="top">
        <div className="brand">
          <span className="logo">◧</span>
          <div>
            <h1>llama token monitor</h1>
            <div className="sub">llama.cpp / llama-swap · strata · token &amp; KV-cache usage</div>
          </div>
        </div>
        <div className="controls">
          <div className="seg seg-source" title="источник данных">
            {SOURCES.map((sc) => (
              <button
                key={sc.id}
                className={source === sc.id ? "on" : ""}
                onClick={() => setSource(sc.id)}
              >
                {sc.label}
              </button>
            ))}
          </div>
          <select className="window" value={hours} onChange={(e) => setHours(Number(e.target.value))} title="time window">
            {HOURS_OPTS.map((h) => (
              <option key={h} value={h}>{windowLabel(h)}</option>
            ))}
          </select>
          {wantSwap && (
            <select value={model} onChange={(e) => setModel(e.target.value)}>
              <option value="">all models</option>
              {models.map((m) => (
                <option key={m} value={m}>{m}</option>
              ))}
            </select>
          )}
          <label className="idle-thr" title="минимальная длительность простоя, которая рисуется пунктиром">
            простой ≥
            <input
              type="number"
              min="0"
              step="10"
              value={idleMin}
              onChange={(e) => setIdleMin(Math.max(0, Number(e.target.value) || 0))}
            />
            s
          </label>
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
        {wantSwap && (
          <>
            <span className={`dot ${status?.collector_alive ? "ok" : "bad"}`} />
            collector {status?.collector_alive ? "live" : "down"}
            {status?.collector_heartbeat_age_s != null && ` · hb ${status.collector_heartbeat_age_s}s ago`}
            <span className="sep">·</span> db: {status?.db_tasks ?? "–"} requests, {status?.db_models ?? "–"} models
            <span className="sep">·</span>
            {live && Array.isArray(live)
              ? `live: ${live.filter((m) => m.status === "loaded").map((m) => m.id).join(", ") || "none loaded"}`
              : "live: n/a"}
          </>
        )}
        {wantSwap && wantStrata && <span className="sep">|</span>}
        {wantStrata && (
          <>
            <span className={`dot ${strataStatus?.collector_alive ? "ok" : "bad"}`} />
            strata collector {strataStatus?.collector_alive ? "live" : "down"}
            <span className="sep">·</span>
            <span className={strataStatus?.source_available ? "" : "bad-text"}>
              source {strataStatus?.source_available ? "ok" : "недоступен"}
            </span>
            <span className="sep">·</span> db: {strataStatus?.db_requests ?? "–"} requests,{" "}
            инстансов: {strataStatus?.db_instances ?? "–"}
            {strataStatus?.last_error ? ` · ${strataStatus.last_error}` : ""}
          </>
        )}
        <span className="last">updated {last ? new Date(last).toLocaleTimeString("en-GB", { hour12: false }) : "–"}</span>
      </div>

      {err && <div className="error">backend error: {err}</div>}

      {wantSwap && (
        <>
          {wantStrata && <h2 className="section-h">llama-swap · journald</h2>}
          <section className="cards">
            <Stat label="Requests" value={fmtTokExact(s.requests)} sub={`${fmtTokExact(s.completed)} completed${s.truncated ? ` · ${s.truncated} truncated` : ""}`} />
            <Stat label="Prompt total" value={fmtTok(tk.prompt_total)} sub="full prompt = new + cached" accent="blue" />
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
                  <IdleLegend kinds={idleKinds} separator />
                </div>
              </div>
              {chart ? <AreaChart xs={chart.xs} series={chart.tok} stacked height={190} yFmt={fmtTok} idle={idleWins} /> : <div className="chart-empty">loading…</div>}
            </div>

            <div className="panel">
              <div className="panel-h">
                <h2>Requests / min</h2>
                <div className="legend"><IdleLegend kinds={idleKinds} /></div>
              </div>
              {chart ? <BarChart xs={chart.xs} values={chart.req.values} yFmt={(v) => Math.round(v)} idle={idleWins} /> : <div className="chart-empty">loading…</div>}
            </div>

            <div className="panel">
              <div className="panel-h">
                <h2>Generation speed</h2>
                <div className="legend">
                  <span><i style={{ background: "#c084fc" }} />throughput (wall, slots merged)</span>
                  <span><i style={{ background: "#8b5cf6" }} />per-request final</span>
                  <span><i style={{ background: "#2ea66b" }} />live per-slot</span>
                  <IdleLegend kinds={idleKinds} separator />
                </div>
              </div>
              {chart ? <AreaChart xs={chart.xs} series={chart.gen} height={130} yFmt={(v) => v.toFixed(0)} idle={idleWins} /> : <div className="chart-empty">loading…</div>}
            </div>

            <div className="panel">
              <div className="panel-h">
                <h2>Prefill speed</h2>
                <div className="legend"><IdleLegend kinds={idleKinds} /></div>
              </div>
              {chart ? <AreaChart xs={chart.xs} series={chart.prefill} height={130} yFmt={(v) => v.toFixed(0)} idle={idleWins} /> : <div className="chart-empty">loading…</div>}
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

            <div className="panel span2">
              <div className="panel-h">
                <h2>Простои (≥ {idleMin} с)</h2>
                <div className="legend"><IdleLegend kinds={idleKinds} /></div>
              </div>
              <IdleWindowTable windows={idleWins} />
            </div>
          </section>
        </>
      )}

      {wantStrata && (
        <>
          <h2 className="section-h">strata · {st.requests ?? "–"} запросов в окне</h2>
          <section className="cards cards-strata">
            <Stat label="Requests" value={fmtTokExact(st.requests)}
              sub={st.requests ? `${fmtTokExact(st.requests_with_tokens)} с данными по токенам` : "нет данных"}
              accent="blue" />
            <Stat label="Prompt (in)" value={fmtTok(stk.prompt_total)}
              sub={`new ${fmtTok(stk.prompt_new)} · cached ${fmtTok(stk.prompt_cached)}`} accent="blue" />
            <Stat label="Generated" value={fmtTok(stk.generated)} sub="output tokens" accent="purple" />
            <Stat label="Cache share" value={fmtPct(st.cache_hit_rate)} sub="reused / prompt tokens" accent="teal" />
            <Stat label="Decode" value={fmtTps(sts.decode_tps)}
              sub={`avg ${fmtTps(sts.decode_tps_mean)} · prefill ${fmtTps(sts.prefill_tps)}`}
              accent="purple" />
            <Stat label="Slot occupancy" value={fmtDur((so.busy_s || 0) * 1000)}
              sub={`1 слот ${fmtDur((so.slots_1_s || 0) * 1000)} · 2 слота ${fmtDur((so.slots_2_s || 0) * 1000)} · простой ${fmtDur((so.idle_s || 0) * 1000)}`} />
          </section>

          <section className="grid">
            <div className="panel">
              <div className="panel-h">
                <h2>Slot occupancy</h2>
                <div className="legend">
                  <span><i style={{ background: "#4f8cff" }} />1 слот</span>
                  <span><i style={{ background: "#c084fc" }} />2 слота</span>
                  <IdleLegend kinds={idleKinds} separator />
                </div>
              </div>
              {strataChart ? <AreaChart xs={strataChart.xs} series={strataChart.occupancy} stacked height={130} yFmt={(v) => v.toFixed(0) + "%"} yMax={100} idle={strataWins} /> : <div className="chart-empty">loading…</div>}
            </div>

            <div className="panel">
              <div className="panel-h">
                <h2>Generation speed</h2>
                <div className="legend">
                  <span><i style={{ background: "#c084fc" }} />tok/s (wall)</span>
                  <span><i style={{ background: "#8b5cf6" }} />decode per request</span>
                  <IdleLegend kinds={idleKinds} separator />
                </div>
              </div>
              {strataChart ? <AreaChart xs={strataChart.xs} series={strataChart.speed} height={130} yFmt={(v) => v.toFixed(0)} idle={strataWins} /> : <div className="chart-empty">loading…</div>}
            </div>

            <div className="panel span2">
              <div className="panel-h">
                <h2>Token flow</h2>
                <div className="legend">
                  <span><i style={{ background: "#2ea66b" }} />cached</span>
                  <span><i style={{ background: "#4f8cff" }} />new</span>
                  <span><i style={{ background: "#c084fc" }} />generated</span>
                  <IdleLegend kinds={idleKinds} separator />
                </div>
              </div>
              {strataChart ? <AreaChart xs={strataChart.xs} series={strataChart.tok} stacked height={150} yFmt={fmtTok} idle={strataWins} /> : <div className="chart-empty">loading…</div>}
            </div>

            <div className="panel">
              <div className="panel-h">
                <h2>Requests / bucket</h2>
                <div className="legend"><IdleLegend kinds={idleKinds} /></div>
              </div>
              {strataChart ? <BarChart xs={strataChart.xs} values={strataChart.req.values} height={120} color="#2ea66b" yFmt={(v) => Math.round(v)} idle={strataWins} /> : <div className="chart-empty">loading…</div>}
            </div>

            <div className="panel">
              <div className="panel-h"><h2>Источник</h2></div>
              <table className="tbl">
                <tbody>
                  <tr><td>движок</td><td className="mono">{strataStatus?.live?.engine?.engine || "–"}</td></tr>
                  <tr><td>модель</td><td className="mono">{strataStatus?.live?.engine?.model || "–"}</td></tr>
                  <tr><td>live</td><td className="mono">
                    {strataStatus?.live?.live
                      ? `${strataStatus.live.live.state} · running ${strataStatus.live.live.running ?? "–"} · ${fmtTps(strataStatus.live.live.tok_s)}`
                      : "недоступен"}
                  </td></tr>
                  <tr><td>инстансов</td><td className="mono">{(st.instances || []).length}</td></tr>
                  <tr><td>событий собрано</td><td className="mono">{strataStatus?.cursor?.offset ?? "–"} байт</td></tr>
                  <tr><td>покрытие данных</td><td className="mono">
                    {st.completeness?.coverage_from ? `${fmtTime(st.completeness.coverage_from)} → ${fmtTime(st.completeness.coverage_to)}` : "–"}
                  </td></tr>
                  <tr><td>токены (engine log)</td><td className="mono">
                    {st.engine_log_reference
                      ? `${fmtTok(st.engine_log_reference.prompt_tokens)} in / ${fmtTok(st.engine_log_reference.generated)} out`
                      : "–"}
                  </td></tr>
                  <tr><td>totals движка</td><td className="mono">
                    {st.totals_since_engine
                      ? `${fmtTokExact(st.totals_since_engine.requests)} req · ${fmtTok(st.totals_since_engine.prompt_tokens)} in · ${fmtTok(st.totals_since_engine.output_tokens)} out`
                      : "–"}
                  </td></tr>
                </tbody>
              </table>
            </div>

            <div className="panel span2">
              <div className="panel-h">
                <h2>Простои (≥ {idleMin} с)</h2>
                <div className="legend"><IdleLegend kinds={idleKinds} /></div>
              </div>
              <IdleWindowTable windows={strataWins} note={strataIdle?.note} incomplete={strataIdle?.incomplete} />
            </div>
          </section>
        </>
      )}

      <footer className="foot">
        {wantSwap && <>data from <span className="mono">journalctl -u llama-swap</span></>}
        {wantSwap && wantStrata && " · "}
        {wantStrata && <>strata from <span className="mono">events.jsonl + /metrics</span></>}
        {" "}· stored in the monitor DB · window {windowLabel(hours)}
        {s.range?.from ? ` · span ${fmtDur(s.range.to - s.range.from)}` : ""}
        {wantStrata && strataWins.length ? ` · простоев: ${strataWins.filter((w) => w.kind === "idle").length}` : ""}
      </footer>
    </div>
  );
}
