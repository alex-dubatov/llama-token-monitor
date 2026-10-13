// Lightweight SVG chart components (no external chart lib).
import { useMemo } from "react";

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
 * Stacked / multi-series area chart.
 * series: [{name, color, values: number[]}]  (aligned with xs)
 * xs: number[] (timestamps in ms)
 */
export function AreaChart({ xs, series, height = 180, yFmt = (v) => v, stacked = false }) {
  const W = 900, H = height, padL = 54, padR = 12, padT = 12, padB = 26;
  const iw = W - padL - padR, ih = H - padT - padB;

  const { max, xScale } = useMemo(() => {
    const n = xs.length;
    let mx = 0;
    if (stacked) {
      const sums = xs.map((_, i) => series.reduce((a, s) => a + (s.values[i] || 0), 0));
      mx = Math.max(1, ...sums);
    } else {
      for (const s of series) for (const v of s.values) mx = Math.max(mx, v || 0);
    }
    const xScale = (i) => padL + (n <= 1 ? iw / 2 : (i / (n - 1)) * iw);
    return { max: niceMax(mx), xScale };
  }, [xs, series, stacked, iw]);

  const yScale = (v) => padT + ih - (v / max) * ih;
  if (!xs.length) return <div className="chart-empty">no data in window</div>;

  // build stacked or flat path per series
  const prev = xs.map(() => 0); // running sum for stacking
  const paths = series.map((s) => {
    const pts = xs.map((_, i) => {
      const base = stacked ? prev[i] : 0;
      const val = s.values[i] || 0;
      const x = xScale(i);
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
          `L${pts[0].x.toFixed(1)},${yScale(stacked ? 0 : 0).toFixed(1)} Z`
        : "";
    return { name: s.name, color: s.color, line, area, pts };
  });

  // y gridlines
  const grid = 4;
  const yticks = Array.from({ length: grid + 1 }, (_, i) => (max / grid) * i);
  // x ticks (~6)
  const xt = Math.max(1, Math.floor(xs.length / 6));
  const span = xs.length ? xs[xs.length - 1] - xs[0] : 0;

  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="chart" role="img">
      {yticks.map((v, i) => (
        <g key={i}>
          <line x1={padL} x2={W - padR} y1={yScale(v)} y2={yScale(v)} className="grid" />
          <text x={padL - 6} y={yScale(v) + 4} textAnchor="end" className="tick">{yFmt(v)}</text>
        </g>
      ))}
      {xs.map((t, i) =>
        i % xt === 0 ? (
          <text key={i} x={xScale(i)} y={H - 8} textAnchor="middle" className="tick">
            {tickLabel(t, span)}
          </text>
        ) : null
      )}
      {paths.map((p) => (
        <g key={p.name}>
          {p.area && <path d={p.area} fill={p.color} opacity={0.18} />}
          {p.line && <path d={p.line} fill="none" stroke={p.color} strokeWidth={1.6} />}
        </g>
      ))}
    </svg>
  );
}

/**
 * Bar chart of values (e.g. requests per bucket).
 */
export function BarChart({ xs, values, height = 120, color = "#4f8cff", yFmt = (v) => v }) {
  const W = 900, H = height, padL = 54, padR = 12, padT = 10, padB = 26;
  const iw = W - padL - padR, ih = H - padT - padB;
  const n = xs.length;
  const mx = niceMax(Math.max(1, ...values));
  const bw = n ? Math.max(1, (iw / n) * 0.8) : 1;
  const xScale = (i) => padL + (n <= 1 ? iw / 2 : (i + 0.5) / n * iw);
  const yScale = (v) => padT + ih - (v / mx) * ih;
  if (!n) return <div className="chart-empty">no data in window</div>;
  const xt = Math.max(1, Math.floor(n / 6));
  const span = n ? xs[n - 1] - xs[0] : 0;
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
      {values.map((v, i) => (
        <rect
          key={i}
          x={xScale(i) - bw / 2}
          y={yScale(v)}
          width={bw}
          height={Math.max(0, yScale(0) - yScale(v))}
          fill={color}
          opacity={0.85}
        />
      ))}
      {xs.map((t, i) =>
        i % xt === 0 ? (
          <text key={i} x={xScale(i)} y={H - 8} textAnchor="middle" className="tick">
            {tickLabel(t, span)}
          </text>
        ) : null
      )}
    </svg>
  );
}
