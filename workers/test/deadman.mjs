import assert from "node:assert/strict";
import { checkDeadman } from "../src/deadman.js";

const now = new Date("2026-12-29T12:10:00.000Z");

const fakeR2 = {
  data: {
    "chains/gcp/head.json": JSON.stringify({ seq: 100, hash: "abc", at: "2026-12-29T12:08:00.000Z" }),
    "chains/oracle-a/head.json": JSON.stringify({ seq: 50, hash: "def", at: "2026-12-29T12:02:00.000Z" }),
    // oracle-b missing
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
              return { body: JSON.stringify({ seq: 200, hash: "cf", at: "2026-12-29T12:09:00.000Z" }) };
            }
            return null;
          },
        };
      },
    };
  },
};

let webhookPayloads = [];
const fakeFetch = async (url, init) => {
  if (url === "https://alerts.example/hook") {
    webhookPayloads.push(JSON.parse(init.body));
    return { ok: true, status: 200 };
  }
  if (url.endsWith("/chains/github/head.json")) {
    return { ok: true, status: 200, json: async () => ({ seq: 300, hash: "gh", at: "2026-12-29T12:07:00.000Z" }) };
  }
  return { ok: false, status: 404 };
};

const env = {
  DB: fakeDb,
  PROBE_R2: fakeR2,
  DEADMAN_HEADS_BASE_URL: "https://raw.githubusercontent.com/ateeqkhan11/outage-telemetry/data",
  DEADMAN_WEBHOOK_URL: "https://alerts.example/hook",
  DEADMAN_MAX_AGE_MIN: "5",
};

const res = await checkDeadman(env, now, fakeFetch);
assert.equal(res.ok, false);
assert.deepEqual(res.stale, ["oracle-a", "oracle-b"]);
assert.equal(res.networks.cloudflare.stale, false);
assert.equal(res.networks.github.stale, false);
assert.equal(res.networks.gcp.stale, false);
assert.equal(res.networks["oracle-a"].stale, true);
assert.equal(res.networks["oracle-a"].age_min, 8);
assert.equal(res.networks["oracle-b"].stale, true);
assert.equal(res.networks["oracle-b"].reason, "no head found");
assert.equal(webhookPayloads.length, 1);
assert.deepEqual(webhookPayloads[0].stale, ["oracle-a", "oracle-b"]);

console.log("deadman test passed");
