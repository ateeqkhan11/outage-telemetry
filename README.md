# outage-telemetry

> The Nimbus Index app (app.nimbusindex.com) and website (nimbusindex.com) now live in a private repository. This
> repository keeps the probes, the public data branch, the public keys and the methodology rules.

A reference index in development, built on selected AWS us-east-1 API checks, with early data collection under way.

Probes call five core AWS services every minute. An outage counts only
when probes run by **two different operators** see the same service failing while their own connection is working.

- **Who it's for:** parametric insurers, MGAs and reinsurers who need the data that decides a payout to come from an
  independent source.

## What gets measured

Every minute, from each probe network:

| Check | Call | Set-up needed |
|---|---|---|
| control | HTTPS GET to a site outside AWS | none |
| s3 | `GetObject` on one tiny file | a bucket with `probe.txt` |
| dynamodb | `GetItem` on one item | an on-demand table |
| lambda | `Invoke` a do-nothing function | one function |
| ec2 | `DescribeInstances` | none (works on an empty account) |
| sts | `GetCallerIdentity` | none |

The **control** check is what keeps a probe's own problems out of the data. If a probe can't reach the outside world,
that minute is marked "probe down" for that network instead of counting as an AWS failure.

Each failure also gets a **kind**:
- `server_error`: HTTP 5xx
- `timeout`
- `network`: no connection
- `throttled`
- `client_error`: HTTP 4xx, such as bad credentials
- `other`

Only the kinds listed in `trigger_v1.json` count toward an outage. A `client_error` proves AWS answered, so it never
counts as AWS being down.

## Probe networks

| Network | Runs on | Operator | Schedule |
|---|---|---|---|
| `github` | GitHub Actions | Microsoft (Azure) | Every 5 minutes, probing once a minute for 6 minutes |
| `azure` | Azure Functions | Microsoft | Every minute |
| `cloudflare` | Cloudflare Workers | Cloudflare | Every minute |

GitHub's hosted runners are Azure machines, so `github` and `azure` count as **one operator**.

## Record format

Each record (one check, one minute, one network) is a line of JSON with:
- `seq`: its position on that network's chain;
- `prev`: the hash of the record before it;
- `hash`: the SHA-256 of its canonical JSON;
- `sig`: an Ed25519 value over that hash, made with the network's private key.

The canonical JSON has sorted keys, no spaces, ASCII text only and integers only, and is identical in Python and
JavaScript (tested). See [docs/RECORD_FORMAT.md](docs/RECORD_FORMAT.md).

- **Public keys** are in `keys/<network>.pub`. Private keys live only in each platform's secrets.
- **Per-minute storage:** one file per minute. For now these are committed to this repo's public **`data` branch**,
  which is independent of AWS. Set the repository variable `STORAGE=r2` to switch to Cloudflare R2, which is
  needed within a few weeks because the data branch grows by a few MB a day. Results are never stored in AWS, the
  thing being measured.
- **Daily file:** once a day, a workflow builds one file per network, plus a manifest of SHA-256 hashes, and
  commits them to the **`data` branch**.

## Repository layout

```
probe/                 Python probe (GitHub Actions, Azure, local)
  checks.py            the six checks and failure classification (swap in SRE's script here)
  chain.py             hash chain and Ed25519 record fields
  run.py               probe every minute, seal, save
  store.py             Cloudflare R2 or a local folder
  daily.py             build each day's files and manifest
  detect.py            outage events from all networks, using trigger_v1.json
  verify.py            check a results file against the public keys
workers/               Cloudflare Workers probe (JavaScript, same record format)
azure/                 Azure Functions timer (uses the Python probe)
infra/aws/             AWS account setup and the least-privilege policy
.github/workflows/     probe-github (scheduled probe) and daily-file
trigger_v1.json        draft outage rules for the advisors
keys/                  public keys (commit) - never private ones
```

## Sprint 1 checklist (2–8 November)

1. **Repo and AWS account.**
   - Create the public GitHub repo, push this, and protect `main`. Only `daily-file` pushes, to `data`.
   - Set up the AWS account: [infra/aws/SETUP.md](infra/aws/SETUP.md) covers root MFA, the $5 budget alarm and the
     probe-only user.
2. **The five test resources.** Also in [infra/aws/SETUP.md](infra/aws/SETUP.md).
3. **Run locally.** Use SRE's script in `probe/checks.py` if it differs from what's here.
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
   .venv/bin/python scripts/genkey.py --network local        # prints the private key once
   export PROBE_SIGNING_KEY=...  AWS_ACCESS_KEY_ID=...  AWS_SECRET_ACCESS_KEY=...
   export PROBE_BUCKET=...  PROBE_TABLE=outage-probe  PROBE_FUNCTION=outage-probe-hello
   .venv/bin/python -m probe.run --network local --minutes 30 --local out
   .venv/bin/python -m probe.daily --date $(date -u +%F) --keys keys --local out
   ```
   Expect every check `ok`, and timings of a few hundred milliseconds at most.
4. **GitHub Actions to R2.**
   - Create a Cloudflare account and an R2 bucket named `outage-telemetry`, then an R2 API token.
   - Run `scripts/genkey.py --network github` and commit `keys/github.pub`.
   - Add the repository **secrets**: `PROBE_AWS_ACCESS_KEY_ID`, `PROBE_AWS_SECRET_ACCESS_KEY`,
     `PROBE_SIGNING_KEY_GITHUB`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`.
   - Add the repository **variables**: `R2_BUCKET`, `PROBE_BUCKET`, `PROBE_TABLE`, `PROBE_FUNCTION`.
   - Enable the workflows. The next day, run `daily-file` and check the longest gap in the manifest.
5. **If there's time: Azure.** Run `scripts/genkey.py --network azure`, then deploy `azure/` with the `probe` package
   copied in.
6. **Next week: Cloudflare.**
   ```bash
   cd workers && npm install && npx wrangler secret put PROBE_SIGNING_KEY && npx wrangler deploy
   ```
   Also put the two AWS keys as Worker secrets, and run `scripts/genkey.py --network cloudflare`.

**Done by Sunday** means: the repo is live, there are at least 24 hours of GitHub results in R2, and the first
`data` commit exists.

## Tests

```bash
.venv/bin/python -m pytest -q        # 13 tests, no network; the cross-language test needs node
```

## Known limits (v1)

- **GitHub is the gappiest network.** Its schedule is often late, so its manifest will show gaps. That's expected and
  why it doesn't count as independent of Azure.
- **Regional services only.** A single availability zone going down is planned for Q1.
- **Each network sees one path to AWS.** It measures what a customer on that network would experience.
- **Monitor the monitor.** If our own pipeline stops, the daily manifest shows it as gaps, never as AWS being down.

## Probe locations and timeouts

| Probe | Where it runs | Notes |
|---|---|---|
| GitHub Actions | GitHub-hosted runner | |
| Cloudflare Worker | Cloudflare edge | |
| AWS Lambda reference probe | AWS `us-west-2` | Reference only, never votes |
| `gcp` VM | `us-east1` (South Carolina) | Shadow |
| `oracle-a`, `oracle-b` VMs | Phoenix (`us-phoenix-1`) or San Jose (`us-sanjose-1`), never Ashburn | Shadow |

Timeouts for every probe check: connect timeout 3 s, read timeout 5 s, one attempt and no retries. The control check (a site outside AWS) has a 5 s timeout.
