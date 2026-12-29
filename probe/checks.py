"""The checks one probe network runs every minute: five AWS API calls plus one control check.

The control check calls a site outside AWS (and outside the probe's own host where possible). If it fails too,
the probe's own connection is the problem, so that minute is marked "probe down" rather than counted as an AWS
failure.

Each check is a plain function that raises on failure. To use SRE's probe script instead, replace `aws_checks`
with its calls; `run_check` and the record format stay the same.

Settings come from environment variables (see README):
  PROBE_REGIONS                    comma-separated AWS regions to probe (default us-east-1)
  PROBE_BUCKET, PROBE_OBJECT_KEY   S3 object to read (default probe.txt)
  PROBE_TABLE, PROBE_TABLE_KEY     DynamoDB table and the item key as JSON, e.g. {"pk": {"S": "probe"}}
  PROBE_FUNCTION                   Lambda function name (non-default regions need PROBE_FUNCTION_<REGION>)
  PROBE_CONTROL_URL                control site (default Google's 204 endpoint)
For non-default regions, region-specific overrides (e.g. PROBE_BUCKET_US_WEST_2) take precedence over the base
PROBE_* variable when set.
AWS credentials come from the usual AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Callable, Dict, List, Mapping, Optional, Tuple

TARGET_REGION = "us-east-1"
CONTROL_URL = "https://www.google.com/generate_204"
TIMEOUT_S = 5

Check = Tuple[str, str, Callable[[], None]]          # (service, operation, function that raises on failure)


def probe_regions(env: Mapping[str, str] = os.environ) -> List[str]:
    """Parse PROBE_REGIONS (comma-separated, default us-east-1) while preserving order and removing duplicates."""
    raw = env.get("PROBE_REGIONS", "")
    if not raw.strip():
        return [TARGET_REGION]
    seen = set()
    out: List[str] = []
    for item in raw.split(","):
        reg = item.strip()
        if reg and reg not in seen:
            seen.add(reg)
            out.append(reg)
    return out or [TARGET_REGION]


def region_env(
    env: Mapping[str, str],
    name: str,
    region: str = TARGET_REGION,
    default: Optional[str] = None,
    require_override: bool = False,
) -> str:
    """Read a PROBE_* setting, preferring a region-suffixed override (e.g. PROBE_BUCKET_US_WEST_2) when set.

    When `require_override=True` and `region != TARGET_REGION`, raises a clear ValueError if the
    region-specific override is missing instead of silently falling back to the us-east-1 name.
    """
    suffix = region.upper().replace("-", "_")
    suffixed = f"{name}_{suffix}"
    if suffixed in env and env[suffixed]:
        return env[suffixed]
    if require_override and region != TARGET_REGION:
        raise ValueError(
            f"Missing required {suffixed} for non-default region {region!r}; "
            f"refusing to fall back to {TARGET_REGION} {name}"
        )
    if default is None:
        return env[name]
    return env.get(name, default)


def aws_checks(env: Mapping[str, str] = os.environ, region: str = TARGET_REGION) -> List[Check]:
    import boto3
    from botocore.config import Config

    # one attempt, short timeouts: retries would hide exactly the failures we are here to record
    cfg = Config(region_name=region, connect_timeout=3, read_timeout=TIMEOUT_S,
                 retries={"max_attempts": 1, "mode": "standard"})
    s3 = boto3.client("s3", config=cfg)
    ddb = boto3.client("dynamodb", config=cfg)
    lam = boto3.client("lambda", config=cfg)
    ec2 = boto3.client("ec2", config=cfg)
    sts = boto3.client("sts", config=cfg, endpoint_url=f"https://sts.{region}.amazonaws.com")
    bucket = region_env(env, "PROBE_BUCKET", region, require_override=True)
    obj_key = region_env(env, "PROBE_OBJECT_KEY", region, "probe.txt")
    table = region_env(env, "PROBE_TABLE", region, require_override=True)
    key = json.loads(region_env(env, "PROBE_TABLE_KEY", region, '{"pk": {"S": "probe"}}'))
    fn_name = region_env(env, "PROBE_FUNCTION", region, require_override=True)

    def s3_get():
        s3.get_object(Bucket=bucket, Key=obj_key)["Body"].read()

    def ddb_get():
        ddb.get_item(TableName=table, Key=key)

    def lambda_invoke():
        r = lam.invoke(FunctionName=fn_name, Payload=b"{}")
        if r.get("FunctionError"):
            raise RuntimeError("FunctionError:" + r["FunctionError"])

    def ec2_describe():
        ec2.describe_instances(MaxResults=5)

    def sts_identity():
        sts.get_caller_identity()

    return [("s3", "GetObject", s3_get), ("dynamodb", "GetItem", ddb_get), ("lambda", "Invoke", lambda_invoke),
            ("ec2", "DescribeInstances", ec2_describe), ("sts", "GetCallerIdentity", sts_identity)]


def control_check(env: Mapping[str, str] = os.environ) -> Check:
    url = env.get("PROBE_CONTROL_URL", CONTROL_URL)

    def get():
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as r:
            if r.status >= 400:
                raise RuntimeError(f"HTTP {r.status}")

    return ("control", "HTTPS GET", get)


def _ascii(text: str, limit: int = 160) -> str:
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in text)[:limit]


THROTTLE_CODES = {"Throttling", "ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded",
                  "SlowDown", "ProvisionedThroughputExceededException", "RequestThrottled"}
TIMEOUTS = {"ReadTimeoutError", "ConnectTimeoutError", "TimeoutError", "timeout"}
NETWORK = {"EndpointConnectionError", "ConnectionClosedError", "ConnectionError", "URLError", "ProxyConnectionError",
           "SSLError", "gaierror", "ConnectionResetError", "ConnectionRefusedError"}


def classify(code: str, status, exc_name: str) -> str:
    """What kind of failure this was. Only some kinds mean the service was down (see fail_kinds in trigger_v1.json):
    AWS answering "your credentials are wrong" (client_error) proves the service was up."""
    if code in THROTTLE_CODES or status == 429:
        return "throttled"
    if status is not None and status >= 500:
        return "server_error"
    if status is not None and 400 <= status < 500:
        return "client_error"
    if exc_name in TIMEOUTS:
        return "timeout"
    if exc_name in NETWORK:
        return "network"
    return "other"


def run_check(fn: Callable[[], None]) -> dict:
    """Run one check and describe the outcome with integers and ASCII strings only."""
    t0 = time.perf_counter()
    try:
        fn()
        return {"ok": True, "kind": "ok", "latency_ms": int(round((time.perf_counter() - t0) * 1000)), "error": None, "status": None}
    except Exception as e:                                   # every failure is data
        name = type(e).__name__
        status, code = getattr(e, "status", None), name
        resp = getattr(e, "response", None)
        if isinstance(resp, dict):                           # botocore ClientError
            code = resp.get("Error", {}).get("Code") or code
            status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status is None and getattr(e, "code", None) and isinstance(getattr(e, "code"), int):
            status = e.code                                  # urllib HTTPError
        status = int(status) if status is not None else None
        return {"ok": False, "kind": classify(code, status, name), "latency_ms": int(round((time.perf_counter() - t0) * 1000)),
                "error": _ascii(f"{code}: {e}"), "status": status}
