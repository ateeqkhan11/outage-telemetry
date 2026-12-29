// Dead-man check for NimbusIndex probe networks (code only; deploy with wrangler when ready).
// - Explicit monitored list with a per-network start_date; networks without a start_date (or future
//   start_date) are NOT monitored.
// - Thresholds: age > 300 s (5 min) by default, and age > 900 s (15 min) for github.
// - Reads github heads strictly from the data branch URL (never R2); cloudflare from D1; VM networks from R2.
// - Alerts ONLY on state transitions (ok -> stale or stale -> ok), stored in KV (DEADMAN_KV), D1 (DB),
//   and saves the delivered state only after the webhook succeeds; undelivered alerts stay pending and are
//   retried on the next scheduled run (with no webhook configured the alert stays pending and is logged loudly).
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

async function readUploadAlert(net, env, fetchImpl) {
  // Only VM spool uploaders write these alerts.
  if (!["gcp", "oracle-a", "oracle-b"].includes(net)) return null;
  const key = `chains/${net}/upload_alert.json`;
  if (env.PROBE_R2 && typeof env.PROBE_R2.get === "function") {
    const obj = await env.PROBE_R2.get(key);
    if (obj) return JSON.parse(await obj.text());
    return null;
  }
  if (env.DEADMAN_HEADS_BASE_URL) {
    const base = env.DEADMAN_HEADS_BASE_URL.replace(/\/+$/, "");
    const r = await fetchImpl(`${base}/${key}`, {
      headers: { "User-Agent": "outage-telemetry-deadman" },
      signal: AbortSignal.timeout(8000),
    });
    if (r.ok) return await r.json();
    if (r.status === 404) return null;
    throw new Error(`HTTP ${r.status}`);
  }
  return null;
}

function normalizeState(raw) {
  const out = {};
  for (const [net, v] of Object.entries(raw || {})) {
    if (v && typeof v === "object") out[net] = { stale: Boolean(v.stale), pending: Boolean(v.pending) };
    else out[net] = { stale: Boolean(v), pending: false };
  }
  return out;
}

async function loadPrevState(env) {
  if (env.DEADMAN_KV && typeof env.DEADMAN_KV.get === "function") {
    const raw = await env.DEADMAN_KV.get("deadman:state");
    return { backend: "kv", state: normalizeState(raw ? JSON.parse(raw) : {}) };
  }
  if (env.DB && typeof env.DB.prepare === "function" && env.DEADMAN_USE_D1_STATE !== "0") {
    try {
      await env.DB.prepare(
        "CREATE TABLE IF NOT EXISTS deadman_state (network TEXT PRIMARY KEY, stale INTEGER NOT NULL, updated_at TEXT NOT NULL)"
      ).run();
      try {
        await env.DB.prepare("ALTER TABLE deadman_state ADD COLUMN pending INTEGER NOT NULL DEFAULT 0").run();
      } catch {
        // column already exists
      }
      const res = await env.DB.prepare("SELECT network, stale, pending FROM deadman_state").all();
      const state = {};
      for (const row of res.results || []) state[row.network] = { stale: Boolean(row.stale), pending: Boolean(row.pending) };
      return { backend: "d1", state };
    } catch {
      // Fall through to in-memory if DB stub doesn't support full SQL
    }
  }
  return { backend: "memory", state: normalizeState(Object.fromEntries(memoryState.entries())) };
}

async function saveState(env, backend, nextState, nowIso) {
  if (backend === "kv" && env.DEADMAN_KV) {
    await env.DEADMAN_KV.put("deadman:state", JSON.stringify(nextState));
    return;
  }
  if (backend === "d1" && env.DB) {
    for (const [net, v] of Object.entries(nextState)) {
      await env.DB.prepare(
        "INSERT INTO deadman_state (network, stale, pending, updated_at) VALUES (?, ?, ?, ?) ON CONFLICT(network) DO UPDATE SET stale = excluded.stale, pending = excluded.pending, updated_at = excluded.updated_at"
      ).bind(net, v.stale ? 1 : 0, v.pending ? 1 : 0, nowIso).run();
    }
    return;
  }
  memoryState.clear();
  for (const [net, v] of Object.entries(nextState)) {
    memoryState.set(net, { stale: Boolean(v.stale), pending: Boolean(v.pending) });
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
      const uploadAlert = await readUploadAlert(net, env, fetchImpl);
      if (uploadAlert && uploadAlert.active) {
        const reason = `uploader quarantined corrupt file ${uploadAlert.file}: ${uploadAlert.reason}`;
        report[net].stale = true;
        report[net].reason = isStale ? `${report[net].reason}; ${reason}` : reason;
        report[net].upload_alert = uploadAlert;
      }
      if (report[net].stale) stale.push(net);
    } catch (e) {
      report[net] = { stale: true, age_s: null, max_age_s: maxAgeS, last_at: null, reason: `check error: ${e.message || e}` };
      stale.push(net);
    }
  }

  const transitions = [];
  let stateBackend = "none";
  let alertDelivered = null;

  if (sendAlert) {
    const loaded = await loadPrevState(env);
    stateBackend = loaded.backend;
    const prev = loaded.state;
    const next = {};
    for (const [net, info] of Object.entries(report)) {
      const p = prev[net] || { stale: false, pending: false };
      const nowStale = Boolean(info.stale);
      // A transition since the last DELIVERED state, or an alert that is still pending delivery.
      const changed = nowStale !== Boolean(p.stale);
      const needsAlert = changed || Boolean(p.pending);
      next[net] = { stale: Boolean(p.stale), pending: needsAlert };
      if (needsAlert) {
        transitions.push({
          network: net,
          from: p.stale ? "stale" : "ok",
          to: nowStale ? "stale" : "ok",
          reason: info.reason,
          retry: Boolean(p.pending),
        });
      }
      next[net].observed = nowStale;
    }

    if (transitions.length > 0) {
      if (!env.DEADMAN_WEBHOOK_URL) {
        alertDelivered = false;
        console.error(
          "ALERT: deadman state change NOT delivered (DEADMAN_WEBHOOK_URL is not configured); keeping alert pending:",
          transitions.map((t) => `${t.network} ${t.from}->${t.to}`).join(", ")
        );
      } else {
        try {
          const r = await fetchImpl(env.DEADMAN_WEBHOOK_URL, {
            method: "POST",
            headers: { "Content-Type": "application/json", "User-Agent": "outage-telemetry-deadman" },
            body: JSON.stringify({ checked_at: now.toISOString(), stale, transitions, networks: report }),
            signal: AbortSignal.timeout(10000),
          });
          alertDelivered = Boolean(r && r.ok);
          if (!alertDelivered) console.error(`ALERT: deadman webhook failed: HTTP ${r && r.status}; will retry next run`);
        } catch (e) {
          alertDelivered = false;
          console.error("ALERT: deadman webhook failed:", e.message || e, "; will retry next run");
        }
      }
    }

    // Save the delivered state only after the webhook succeeds. Otherwise keep the previous delivered
    // state and mark the alert pending so the next scheduled run retries it.
    const saved = {};
    for (const [net, v] of Object.entries(next)) {
      if (transitions.length === 0 || alertDelivered) saved[net] = { stale: v.observed, pending: false };
      else saved[net] = { stale: v.stale, pending: v.pending };
    }
    await saveState(env, stateBackend, saved, now.toISOString());
  }

  return {
    checked_at: now.toISOString(),
    ok: stale.length === 0,
    stale,
    skipped,
    transitions,
    alert_delivered: alertDelivered,
    state_backend: stateBackend,
    networks: report,
  };
}
