// Lightweight SVG chart components (no external chart lib).
import { useMemo } from "react";

// Idle markers are drawn as a dashed line along the X axis: "no work" inside
// the window. A gap in the event log is not the same thing and gets its own
// style ("нет данных"), because there the absence of requests is unobserved.
export const IDLE_STYLE = {
  idle: { color: "#d29922", dash: "7 4", label: "простой" },
  nodata: { color: "#c7d1de", dash: "2 3", label: "нет данных" },
};

export function fmtIdleSec(seconds) {
  const s = Math.max(0, seconds || 0);
  if (s < 60) return `${Math.round(s)} с`;
  if (s < 3600) return `${Math.round(s / 60)} мин`;
  const h = Math.floor(s / 3600);
  const m = Math.round((s % 3600) / 60);
  return m ? `${h} ч ${m} мин` : `${h} ч`;
}

/** Legend entry for the dashed idle marker ("простой" / "нет данных"). */
export function IdleLegend({ kinds = ["idle"], separator = false }) {
  return (
    <>
      {separator ? <span className="legend-sep" /> : null}
      {kinds.map((k) => {
        const st = IDLE_STYLE[k] || IDLE_STYLE.idle;
        return (
          <span key={k} className="legend-idle">
            <i className="dash" style={{ borderTopColor: st.color, borderTopStyle: "dashed" }} />
            {st.label}
          </span>
        );
      })}
    </>
  );
}

function niceMax(v) {
  if (!v || v <= 0) return 1;
  const exp = Math.pow(10, Math.floor(Math.log10(v)));
  const f = v / exp;
  const nf = f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10;
  return nf * exp;
}

// X-axis tick label: plain HH:MM for short spans, DD.MM HH:MM once the
// window stretches past 1.5 days so multi-day charts stay readable.
function tickLabel(t, spanMs) {
  if (spanMs > 36 * 3600 * 1000) {
    const d = new Date(t);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getDate())}.${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  return new Date(t).toLocaleTimeString("en-GB", { hour12: false, hour: "2-digit", minute: "2-digit" });
}

/**
 * Time domain of the chart: the data extent, widened to cover the idle
 * windows. Without this the axis would stop at the last data point and a
 * four-day idle stretch after it would collapse into a zero-width marker.
 * For contiguous buckets the spacing is identical to the old index-based
 * scale, so densely populated windows look exactly as before.
 */
function timeDomain(xs, idle) {
  let t0 = xs.length ? xs[0] : 0;
  let t1 = xs.length ? xs[xs.length - 1] : 1;
  for (const w of idle || []) {
    if (w.from < t0) t0 = w.from;
    if (w.to > t1) t1 = w.to;
  }
  if (t1 <= t0) t1 = t0 + 1;
  return [t0, t1];
}

/** Dashed idle/no-data line along the X axis with a native SVG tooltip. */
function IdleMarks({ xScale, windows, y }) {
  if (!windows || !windows.length) return null;
  // a few pixels above the baseline so the dashed lane does not merge with
  // the 0-gridline into one grey-ish line
  const lane = y - 3;
  return (
    <g className="idle-marks">
      {windows.map((w, i) => {
        const st = IDLE_STYLE[w.kind] || IDLE_STYLE.idle;
        const xa = xScale(w.from);
        const xb = Math.max(xScale(w.to), xa + 0.6);
        return (
          <g key={`${w.from}-${i}`}>
            {/* a faint vertical tick marks where the window starts */}
            <line x1={xa} x2={xa} y1={lane} y2={lane - 5} stroke={st.color} strokeWidth={1} opacity={0.7} />
            <line x1={xa} x2={xb} y1={lane} y2={lane} stroke={st.color} strokeWidth={2.5} strokeDasharray={st.dash}>
              <title>{`${st.label} ${fmtIdleSec(w.seconds)}`}</title>
            </line>
          </g>
        );
      })}
    </g>
  );
}

function xTicks(t0, t1, count = 6) {
  const span = t1 - t0;
  return Array.from({ length: count + 1 }, (_, i) => t0 + (span * i) / count);
}

/**
 * Stacked / multi-series area chart.
 * series: [{name, color, values: number[]}]  (aligned with xs)
 * xs: number[] (timestamps in ms)
 * idle: [{from, to, seconds, kind}] — dashed windows along the X axis
 */
export function AreaChart({ xs, series, height = 180, yFmt = (v) => v, stacked = false, idle = null, yMax = null }) {
  const W = 900, H = height, padL = 54, padR = 12, padT = 12, padB = 26;
  const iw = W - padL - padR, ih = H - padT - padB;

  const { max, xScale, t0, t1 } = useMemo(() => {
    let mx = 0;
    if (stacked) {
      const sums = xs.map((_, i) => series.reduce((a, s) => a + (s.values[i] || 0), 0));
      mx = Math.max(1, ...sums);
    } else {
      for (const s of series) for (const v of s.values) mx = Math.max(mx, v || 0);
    }
    const [a, b] = timeDomain(xs, idle);
    const xScale = (t) => padL + ((t - a) / (b - a)) * iw;
    return { max: yMax != null ? yMax : niceMax(mx), xScale, t0: a, t1: b };
  }, [xs, series, stacked, iw, idle, yMax]);

  const yScale = (v) => padT + ih - (v / max) * ih;
  // a window with no requests at all still has an idle marker to show
  const hasIdle = !!(idle && idle.length);
  if (!xs.length && !hasIdle) return <div className="chart-empty">no data in window</div>;

  // build stacked or flat path per series
  const prev = xs.map(() => 0); // running sum for stacking
  const paths = series.map((s) => {
    const pts = xs.map((t, i) => {
      const base = stacked ? prev[i] : 0;
      const val = s.values[i] || 0;
      const x = xScale(t);
      const yTop = yScale(base + val);
      const yBase = yScale(base);
      prev[i] = base + val;
      return { x, yTop, yBase };
    });
    const line = pts.map((p, i) => `${i ? "L" : "M"}${p.x.toFixed(1)},${p.yTop.toFixed(1)}`).join(" ");
    const area =
      pts.length > 1
        ? line +
          ` L${pts[pts.length - 1].x.toFixed(1)},${yScale(stacked ? prev[prev.length - 1] : 0).toFixed(1)} ` +
          `L${pts[0].x.toFixed(1)},${yScale(0).toFixed(1)} Z`
        : "";
    return { name: s.name, color: s.color, line, area, pts };
  });

  // y gridlines
  const grid = 4;
  const yticks = Array.from({ length: grid + 1 }, (_, i) => (max / grid) * i);
  const ticks = xTicks(t0, t1);
  const spanT = t1 - t0;

  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="chart" role="img">
      {yticks.map((v, i) => (
        <g key={i}>
          <line x1={padL} x2={W - padR} y1={yScale(v)} y2={yScale(v)} className="grid" />
          <text x={padL - 6} y={yScale(v) + 4} textAnchor="end" className="tick">{yFmt(v)}</text>
        </g>
      ))}
      {ticks.map((t, i) => (
        <text key={i} x={xScale(t)} y={H - 8} textAnchor="middle" className="tick">
          {tickLabel(t, spanT)}
        </text>
      ))}
      {paths.map((p) => (
        <g key={p.name}>
          {p.area && <path d={p.area} fill={p.color} opacity={0.18} />}
          {p.line && <path d={p.line} fill="none" stroke={p.color} strokeWidth={1.6} />}
        </g>
      ))}
      {/* drawn last so the dashed lane is never covered by a series */}
      <IdleMarks xScale={xScale} windows={idle} y={padT + ih} />
    </svg>
  );
}

/**
 * Bar chart of values (e.g. requests per bucket), with the same dashed idle
 * markers along the X axis.
 */
export function BarChart({ xs, values, height = 120, color = "#4f8cff", yFmt = (v) => v, idle = null }) {
  const W = 900, H = height, padL = 54, padR = 12, padT = 10, padB = 26;
  const iw = W - padL - padR, ih = H - padT - padB;
  const n = xs.length;
  const [t0, t1] = useMemo(() => timeDomain(xs, idle), [xs, idle]);
  const xScale = (t) => padL + ((t - t0) / (t1 - t0)) * iw;
  const mx = niceMax(Math.max(1, ...values));
  // bar width from the median bucket spacing, so sparse buckets stay visible
  const steps = xs.slice(1).map((t, i) => t - xs[i]).filter((d) => d > 0);
  const medianStep = steps.length ? steps.sort((a, b) => a - b)[Math.floor(steps.length / 2)] : t1 - t0;
  const bw = Math.max(1, ((medianStep / (t1 - t0)) * iw) * 0.8);
  const yScale = (v) => padT + ih - (v / mx) * ih;
  const hasIdle = !!(idle && idle.length);
  if (!n && !hasIdle) return <div className="chart-empty">no data in window</div>;
  const ticks = xTicks(t0, t1);
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="chart" role="img">
      {[0, 0.25, 0.5, 0.75, 1].map((f) => (
        <line key={f} x1={padL} x2={W - padR} y1={yScale(mx * f)} y2={yScale(mx * f)} className="grid" />
      ))}
      {[0, 0.5, 1].map((f, i) => (
        <text key={i} x={padL - 6} y={yScale(mx * f) + 4} textAnchor="end" className="tick">
          {yFmt(mx * f)}
        </text>
      ))}
      {values.map((v, i) => {
        const x = xScale(xs[i]);
        return (
          <rect
            key={i}
            x={x - bw / 2}
            y={yScale(v)}
            width={bw}
            height={Math.max(0, yScale(0) - yScale(v))}
            fill={color}
            opacity={0.85}
          />
        );
      })}
      <IdleMarks xScale={xScale} windows={idle} y={padT + ih} />
      {ticks.map((t, i) => (
        <text key={i} x={xScale(t)} y={H - 8} textAnchor="middle" className="tick">
          {tickLabel(t, t1 - t0)}
        </text>
      ))}
    </svg>
  );
}
