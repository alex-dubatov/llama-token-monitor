// Minimal API client. In dev, Vite proxies /api to the backend (see vite.config.js).
// BASE is overridable so the built app can point at a remote backend.
export const API = import.meta.env.VITE_LTM_API || "";

async function get(path) {
  const r = await fetch(`${API}${path}`, { cache: "no-store" });
  if (!r.ok) throw new Error(`API ${path} -> HTTP ${r.status}`);
  // A stale backend answers unknown routes with the SPA shell (HTML), which
  // otherwise surfaces as "Unexpected token '<'" with no hint of the cause.
  const ctype = (r.headers.get("content-type") || "").toLowerCase();
  if (!ctype.includes("json")) {
    throw new Error(
      `API ${path} -> ${ctype || "unknown content-type"} instead of JSON ` +
        `(backend is older than the frontend build?)`
    );
  }
  return r.json();
}

export const api = {
  health: () => get("/api/health"),
  status: () => get("/api/status"),
  summary: (hours, model) => {
    const q = new URLSearchParams({ hours });
    if (model) q.set("model", model);
    return get(`/api/summary?${q}`);
  },
  timeseries: (hours, interval, model) => {
    const q = new URLSearchParams({ hours, interval });
    if (model) q.set("model", model);
    return get(`/api/timeseries?${q}`);
  },
  tasks: (hours, model, limit = 500) => {
    const q = new URLSearchParams({ hours, limit });
    if (model) q.set("model", model);
    return get(`/api/tasks?${q}`);
  },
  modelEvents: (hours = 72) => get(`/api/model-events?hours=${hours}`),
  liveModels: () => get("/api/live-models"),
  cacheEvents: (hours = 72) => get(`/api/cache-events?hours=${hours}`),
  errors: (hours = 72) => get(`/api/errors?hours=${hours}`),
  modelsKnown: () => get("/api/models-known"),

  // windows where nothing was running (dashed markers on the X axis)
  idle: (hours, minS) => get(`/api/idle?hours=${hours}&min_s=${minS}`),

  // second source: Strata (its own event log + /metrics)
  strataSummary: (hours) => get(`/api/strata/summary?hours=${hours}`),
  strataSeries: (hours) => get(`/api/strata/series?hours=${hours}`),
  strataIdle: (hours, minS) => get(`/api/strata/idle?hours=${hours}&min_s=${minS}`),
  strataStatus: () => get("/api/strata/status"),
  strataLive: () => get("/api/strata/live"),
};
