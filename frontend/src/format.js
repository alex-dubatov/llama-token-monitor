// Display formatting helpers.
const TOK = new Intl.NumberFormat("en-US");

export function fmtTok(n) {
  if (n == null) return "–";
  const abs = Math.abs(n);
  if (abs >= 1e9) return (n / 1e9).toFixed(2) + "B";
  if (abs >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (abs >= 1e4) return (n / 1e3).toFixed(1) + "k";
  return TOK.format(n);
}

export function fmtTokExact(n) {
  return n == null ? "–" : TOK.format(n);
}

export function fmtTps(n) {
  return n == null ? "–" : n.toFixed(1) + " t/s";
}

export function fmtPct(x) {
  return x == null ? "–" : (x * 100).toFixed(1) + "%";
}

export function fmtTime(ms) {
  if (!ms) return "–";
  return new Date(ms).toLocaleTimeString("en-GB", { hour12: false });
}

export function fmtDateTime(ms) {
  if (!ms) return "–";
  return new Date(ms).toLocaleString("en-GB", {
    hour12: false,
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function fmtDur(ms) {
  if (ms == null) return "–";
  if (ms < 0) ms = 0; // guard against clock drift (server vs browser)
  const s = ms / 1000;
  if (s < 60) return s.toFixed(0) + "s";
  if (s < 3600) return Math.floor(s / 60) + "m " + Math.round(s % 60) + "s";
  return Math.floor(s / 3600) + "h " + Math.round((s % 3600) / 60) + "m";
}
