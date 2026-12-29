// Dead-man check for NimbusIndex probe networks (code only; deploy with wrangler when ready).
// Flags any shadow or voting network whose chain head (`chains/<net>/head.json`) is missing or older
// than DEADMAN_MAX_AGE_MIN (default 5 minutes). Independent of probing: never blocks or fails a probe run.

export const DEFAULT_MAX_AGE_MIN = 5;
export const DEFAULT_NETWORKS = ["github", "cloudflare", "gcp", "oracle-a", "oracle-b"];

function parseNetworks(raw) {
  if (!raw || !String(raw).trim()) return DEFAULT_NETWORKS;
  return String(raw)
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

async function readHead(net, env, fetchImpl) {
  if (net === "cloudflare" && env.DB) {
    const row = await env.DB.prepare("SELECT body FROM heads WHERE network = ?").bind(net).first();
    return row ? JSON.parse(row.body) : null;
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

export async function checkDeadman(env, now = new Date(), fetchImpl = fetch) {
  const maxAgeMin = Math.max(1, parseInt(env.DEADMAN_MAX_AGE_MIN || String(DEFAULT_MAX_AGE_MIN), 10));
  const networks = parseNetworks(env.DEADMAN_NETWORKS);
  const report = {};
  const stale = [];

  for (const net of networks) {
    try {
      const head = await readHead(net, env, fetchImpl);
      if (!head || !head.at) {
        report[net] = { stale: true, age_min: null, last_at: null, reason: "no head found" };
        stale.push(net);
        continue;
      }
      const atMs = Date.parse(head.at);
      if (Number.isNaN(atMs)) {
        report[net] = { stale: true, age_min: null, last_at: head.at, reason: "invalid timestamp" };
        stale.push(net);
        continue;
      }
      const ageMin = Math.floor((now.getTime() - atMs) / 60000);
      const isStale = ageMin > maxAgeMin;
      report[net] = {
        stale: isStale,
        age_min: ageMin,
        last_at: head.at,
        seq: head.seq ?? null,
        reason: isStale ? `silent for ${ageMin} min (> ${maxAgeMin} min)` : null,
      };
      if (isStale) stale.push(net);
    } catch (e) {
      report[net] = { stale: true, age_min: null, last_at: null, reason: `check error: ${e.message || e}` };
      stale.push(net);
    }
  }

  const result = {
    checked_at: now.toISOString(),
    max_age_min: maxAgeMin,
    ok: stale.length === 0,
    stale,
    networks: report,
  };

  if (stale.length > 0 && env.DEADMAN_WEBHOOK_URL) {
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
