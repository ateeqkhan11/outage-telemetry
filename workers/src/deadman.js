// Dead-man check for NimbusIndex probe networks (code only; deploy with wrangler when ready).
// - Explicit monitored list with a per-network start_date; networks without a start_date (or future
//   start_date) are NOT monitored.
// - Thresholds: age > 300 s (5 min) by default, and age > 900 s (15 min) for github.
// - Reads github heads strictly from the data branch URL (never R2); cloudflare from D1; VM networks from R2.
// - Alerts ONLY on state transitions (ok -> stale or stale -> ok), stored in KV (DEADMAN_KV), D1 (DB),
//   or in-memory fallback (note: Worker isolate restarts reset in-memory state).
// - GET /deadman calls checkDeadman with { sendAlert: false } and is strictly read-only (never sends webhooks).

export const DEFAULT_MAX_AGE_S = 300;
export const GITHUB_MAX_AGE_S = 900;

export const DEFAULT_MONITORED = {
  github: { start_date: "2026-11-30", max_age_s: GITHUB_MAX_AGE_S },
  cloudflare: { start_date: "2026-11-30", max_age_s: DEFAULT_MAX_AGE_S },
  gcp: { start_date: null, max_age_s: DEFAULT_MAX_AGE_S },
  "oracle-a": { start_date: null, max_age_s: DEFAULT_MAX_AGE_S },
  "oracle-b": { start_date: null, max_age_s: DEFAULT_MAX_AGE_S },
};

// In-memory fallback when neither KV (DEADMAN_KV) nor D1 (DB) is bound.
// Note: Cloudflare Worker isolates can recycle, which resets in-memory state.
const memoryState = new Map();

export function resetMemoryState() {
  memoryState.clear();
}

function getMonitoredConfig(env) {
  if (env.DEADMAN_MONITORED_JSON) {
    return JSON.parse(env.DEADMAN_MONITORED_JSON);
  }
  return DEFAULT_MONITORED;
}

async function readHead(net, env, fetchImpl) {
  if (net === "cloudflare" && env.DB) {
    const row = await env.DB.prepare("SELECT body FROM heads WHERE network = ?").bind(net).first();
    return row ? JSON.parse(row.body) : null;
  }
  // github heads are ALWAYS read from the data branch URL, never from R2.
  if (net === "github") {
    if (!env.DEADMAN_HEADS_BASE_URL) return null;
    const base = env.DEADMAN_HEADS_BASE_URL.replace(/\/+$/, "");
    const r = await fetchImpl(`${base}/chains/github/head.json`, {
      headers: { "User-Agent": "outage-telemetry-deadman" },
      signal: AbortSignal.timeout(8000),
    });
    if (r.ok) return await r.json();
    if (r.status === 404) return null;
    throw new Error(`HTTP ${r.status}`);
  }
  if (env.PROBE_R2 && typeof env.PROBE_R2.get === "function") {
    const obj = await env.PROBE_R2.get(`chains/${net}/head.json`);
    if (obj) return JSON.parse(await obj.text());
  }
  if (env.DEADMAN_HEADS_BASE_URL) {
    const base = env.DEADMAN_HEADS_BASE_URL.replace(/\/+$/, "");
    const r = await fetchImpl(`${base}/chains/${net}/head.json`, {
      headers: { "User-Agent": "outage-telemetry-deadman" },
      signal: AbortSignal.timeout(8000),
    });
    if (r.ok) return await r.json();
    if (r.status === 404) return null;
    throw new Error(`HTTP ${r.status}`);
  }
  return null;
}

async function loadPrevState(env) {
  if (env.DEADMAN_KV && typeof env.DEADMAN_KV.get === "function") {
    const raw = await env.DEADMAN_KV.get("deadman:state");
    return { backend: "kv", state: raw ? JSON.parse(raw) : {} };
  }
  if (env.DB && typeof env.DB.prepare === "function" && env.DEADMAN_USE_D1_STATE !== "0") {
    try {
      await env.DB.prepare(
        "CREATE TABLE IF NOT EXISTS deadman_state (network TEXT PRIMARY KEY, stale INTEGER NOT NULL, updated_at TEXT NOT NULL)"
      ).run();
      const res = await env.DB.prepare("SELECT network, stale FROM deadman_state").all();
      const state = {};
      for (const row of res.results || []) state[row.network] = Boolean(row.stale);
      return { backend: "d1", state };
    } catch {
      // Fall through to in-memory if DB stub doesn't support full SQL
    }
  }
  return { backend: "memory", state: Object.fromEntries(memoryState.entries()) };
}

async function saveState(env, backend, nextState, nowIso) {
  if (backend === "kv" && env.DEADMAN_KV) {
    await env.DEADMAN_KV.put("deadman:state", JSON.stringify(nextState));
    return;
  }
  if (backend === "d1" && env.DB) {
    for (const [net, isStale] of Object.entries(nextState)) {
      await env.DB.prepare(
        "INSERT INTO deadman_state (network, stale, updated_at) VALUES (?, ?, ?) ON CONFLICT(network) DO UPDATE SET stale = excluded.stale, updated_at = excluded.updated_at"
      ).bind(net, isStale ? 1 : 0, nowIso).run();
    }
    return;
  }
  memoryState.clear();
  for (const [net, isStale] of Object.entries(nextState)) {
    memoryState.set(net, Boolean(isStale));
  }
}

export async function checkDeadman(env, now = new Date(), fetchImpl = fetch, options = {}) {
  const sendAlert = Boolean(options.sendAlert);
  const monitored = getMonitoredConfig(env);
  const report = {};
  const stale = [];
  const skipped = [];

  for (const [net, cfg] of Object.entries(monitored)) {
    const startDate = cfg && cfg.start_date ? String(cfg.start_date).trim() : "";
    if (!startDate) {
      skipped.push(net);
      continue;
    }
    const startMs = Date.parse(startDate);
    if (Number.isNaN(startMs) || now.getTime() < startMs) {
      skipped.push(net);
      continue;
    }
    const maxAgeS = Math.max(
      1,
      parseInt(String(cfg.max_age_s ?? (net === "github" ? GITHUB_MAX_AGE_S : DEFAULT_MAX_AGE_S)), 10)
    );

    try {
      const head = await readHead(net, env, fetchImpl);
      if (!head || !head.at) {
        report[net] = { stale: true, age_s: null, max_age_s: maxAgeS, last_at: null, reason: "no head found" };
        stale.push(net);
        continue;
      }
      const atMs = Date.parse(head.at);
      if (Number.isNaN(atMs)) {
        report[net] = { stale: true, age_s: null, max_age_s: maxAgeS, last_at: head.at, reason: "invalid timestamp" };
        stale.push(net);
        continue;
      }
      const ageS = Math.floor((now.getTime() - atMs) / 1000);
      const isStale = ageS > maxAgeS;
      report[net] = {
        stale: isStale,
        age_s: ageS,
        max_age_s: maxAgeS,
        last_at: head.at,
        seq: head.seq ?? null,
        reason: isStale ? `silent for ${ageS}s (> ${maxAgeS}s)` : null,
      };
      if (isStale) stale.push(net);
    } catch (e) {
      report[net] = { stale: true, age_s: null, max_age_s: maxAgeS, last_at: null, reason: `check error: ${e.message || e}` };
      stale.push(net);
    }
  }

  const transitions = [];
  let stateBackend = "none";

  if (sendAlert) {
    const loaded = await loadPrevState(env);
    stateBackend = loaded.backend;
    const prev = loaded.state;
    const next = {};
    for (const [net, info] of Object.entries(report)) {
      const wasStale = Boolean(prev[net]);
      const nowStale = Boolean(info.stale);
      next[net] = nowStale;
      if (nowStale !== wasStale) {
        transitions.push({ network: net, from: wasStale ? "stale" : "ok", to: nowStale ? "stale" : "ok", reason: info.reason });
      }
    }
    await saveState(env, stateBackend, next, now.toISOString());
  }

  const result = {
    checked_at: now.toISOString(),
    ok: stale.length === 0,
    stale,
    skipped,
    transitions,
    state_backend: stateBackend,
    networks: report,
  };

  if (sendAlert && transitions.length > 0 && env.DEADMAN_WEBHOOK_URL) {
    try {
      await fetchImpl(env.DEADMAN_WEBHOOK_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json", "User-Agent": "outage-telemetry-deadman" },
        body: JSON.stringify(result),
        signal: AbortSignal.timeout(10000),
      });
    } catch (e) {
      console.error("deadman webhook failed:", e.message || e);
    }
  }

  return result;
}
