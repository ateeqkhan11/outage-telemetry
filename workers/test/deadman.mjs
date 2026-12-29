import assert from "node:assert/strict";
import { checkDeadman, resetMemoryState } from "../src/deadman.js";

resetMemoryState();
const now = new Date("2026-12-29T12:10:00.000Z");

const fakeR2 = {
  data: {
    // Even if R2 has a stale github head, github MUST be read from data branch URL, not R2!
    "chains/github/head.json": JSON.stringify({ seq: 1, hash: "bad", at: "2026-12-29T00:00:00.000Z" }),
    "chains/gcp/head.json": JSON.stringify({ seq: 100, hash: "abc", at: "2026-12-29T12:04:50.000Z" }), // 310s -> stale
  },
  async get(k) {
    if (!(k in this.data)) return null;
    const v = this.data[k];
    return { text: async () => v };
  },
};

const fakeDb = {
  prepare() {
    return {
      bind(net) {
        return {
          async first() {
            if (net === "cloudflare") {
              return { body: JSON.stringify({ seq: 200, hash: "cf", at: "2026-12-29T12:09:00.000Z" }) }; // 60s -> ok
            }
            return null;
          },
        };
      },
    };
  },
};

const kvStore = new Map();
const fakeKV = {
  async get(k) { return kvStore.get(k) ?? null; },
  async put(k, v) { kvStore.set(k, v); },
};

const webhookPayloads = [];
let webhookOk = true;
const fakeFetch = async (url, init) => {
  if (url === "https://alerts.example/hook") {
    webhookPayloads.push(JSON.parse(init.body));
    return webhookOk ? { ok: true, status: 200 } : { ok: false, status: 500 };
  }
  if (url.endsWith("/chains/github/head.json")) {
    // 10 minutes old (600s): ok for github (15 min = 900s threshold)
    return { ok: true, status: 200, json: async () => ({ seq: 300, hash: "gh", at: "2026-12-29T12:00:00.000Z" }) };
  }
  return { ok: false, status: 404 };
};

const env = {
  DB: fakeDb,
  PROBE_R2: fakeR2,
  DEADMAN_KV: fakeKV,
  DEADMAN_HEADS_BASE_URL: "https://raw.githubusercontent.com/ateeqkhan11/outage-telemetry/data",
  DEADMAN_WEBHOOK_URL: "https://alerts.example/hook",
  DEADMAN_MONITORED_JSON: JSON.stringify({
    github: { start_date: "2026-11-30", max_age_s: 900 },
    cloudflare: { start_date: "2026-11-30", max_age_s: 300 },
    gcp: { start_date: "2026-12-29", max_age_s: 300 },
    "oracle-a": { start_date: null, max_age_s: 300 },        // no start_date -> NOT monitored
    "oracle-b": { start_date: "2027-01-15", max_age_s: 300 }, // future start_date -> NOT monitored
  }),
};

// 1. Read-only GET /deadman (sendAlert: false) MUST NEVER send a webhook
const ro = await checkDeadman(env, now, fakeFetch, { sendAlert: false });
assert.equal(ro.ok, false);
assert.deepEqual(ro.stale, ["gcp"]);
assert.deepEqual(ro.skipped, ["oracle-a", "oracle-b"]);
assert.equal(ro.networks.github.stale, false);
assert.equal(ro.networks.github.age_s, 600);
assert.equal(ro.networks.gcp.age_s, 310);
assert.equal(webhookPayloads.length, 0);

// 2. Scheduled run (sendAlert: true): state transition ok -> stale fires webhook once
const s1 = await checkDeadman(env, now, fakeFetch, { sendAlert: true });
assert.equal(s1.transitions.length, 1);
assert.equal(s1.transitions[0].network, "gcp");
assert.equal(s1.transitions[0].to, "stale");
assert.equal(webhookPayloads.length, 1);

// 3. Second scheduled run with same stale state: NO duplicate webhook
const s2 = await checkDeadman(env, now, fakeFetch, { sendAlert: true });
assert.equal(s2.transitions.length, 0);
assert.equal(webhookPayloads.length, 1);

// 4. Recovery: gcp becomes fresh -> state transition stale -> ok fires recovery webhook once
fakeR2.data["chains/gcp/head.json"] = JSON.stringify({ seq: 101, hash: "abc2", at: "2026-12-29T12:09:30.000Z" });
const s3 = await checkDeadman(env, now, fakeFetch, { sendAlert: true });
assert.equal(s3.ok, true);
assert.equal(s3.transitions.length, 1);
assert.equal(s3.transitions[0].to, "ok");
assert.equal(webhookPayloads.length, 2);


// 5. Webhook failure: state is NOT saved as delivered; the alert stays pending and is retried next run.
kvStore.clear();
webhookPayloads.length = 0;
fakeR2.data["chains/gcp/head.json"] = JSON.stringify({ seq: 102, hash: "abc3", at: "2026-12-29T12:00:00.000Z" }); // stale again
webhookOk = false;
const f1 = await checkDeadman(env, now, fakeFetch, { sendAlert: true });
assert.equal(f1.alert_delivered, false);
assert.equal(webhookPayloads.length, 1);
webhookOk = true;
const f2 = await checkDeadman(env, now, fakeFetch, { sendAlert: true });
assert.equal(f2.transitions.length, 1);
assert.equal(f2.transitions[0].retry, true);
assert.equal(f2.alert_delivered, true);
assert.equal(webhookPayloads.length, 2);
const f3 = await checkDeadman(env, now, fakeFetch, { sendAlert: true });
assert.equal(f3.transitions.length, 0);
assert.equal(webhookPayloads.length, 2);

// 6. No webhook configured: alert stays pending and is logged loudly.
kvStore.clear();
const envNoHook = { ...env, DEADMAN_WEBHOOK_URL: undefined };
const errs = [];
const origErr = console.error;
console.error = (...a) => errs.push(a.join(" "));
const n1 = await checkDeadman(envNoHook, now, fakeFetch, { sendAlert: true });
const n2 = await checkDeadman(envNoHook, now, fakeFetch, { sendAlert: true });
console.error = origErr;
assert.equal(n1.alert_delivered, false);
assert.equal(n2.transitions.length, 1); // still pending -> retried
assert.ok(errs.some((e) => e.includes("DEADMAN_WEBHOOK_URL is not configured")));

// 7. A quarantined upload raises the dead-man alert immediately, even while the head is fresh.
resetMemoryState();
fakeR2.data["chains/gcp/head.json"] = JSON.stringify({ seq: 101, hash: "def", at: "2026-12-29T12:09:50.000Z" });
fakeR2.data["chains/gcp/upload_alert.json"] = JSON.stringify({
  active: true, file: "runs/gcp/2026-12-29/1209.jsonl", reason: "empty file",
});
const integrity = await checkDeadman(env, now, fakeFetch, { sendAlert: true });
assert.equal(integrity.networks.gcp.stale, true);
assert.match(integrity.networks.gcp.reason, /uploader quarantined corrupt file/);
assert.equal(integrity.alert_delivered, true);
delete fakeR2.data["chains/gcp/upload_alert.json"];
const cleared = await checkDeadman(env, now, fakeFetch, { sendAlert: true });
assert.equal(cleared.networks.gcp.stale, false);

console.log("deadman test passed");
