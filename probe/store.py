"""Where results go: Cloudflare R2 in production, a local folder for testing.

Layout (identical in both):
  chains/<network>/head.json                 last seq and hash on that network's chain
  runs/<network>/<YYYY-MM-DD>/<HHMM>.jsonl   one object per probed minute (R2 can't append to an object)
  daily/<YYYY-MM-DD>/<network>.jsonl         the day's records in order, built by probe.daily
  daily/<YYYY-MM-DD>/manifest.json           counts, gaps, chain check and file hashes for the day
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import List, Optional


class LocalStore:
    def __init__(self, root: str):
        self.root = Path(root)

    def get(self, key: str) -> Optional[bytes]:
        p = self.root / key
        return p.read_bytes() if p.exists() else None

    def put(self, key: str, data: bytes) -> None:
        p = self.root / key
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)

    def put_if_absent(self, key: str, data: bytes) -> bool:
        p = self.root / key
        if p.exists():
            if p.read_bytes() == data:
                return True
            raise FileExistsError(f"{key} already exists with different bytes")
        self.put(key, data)
        return True

    def list(self, prefix: str) -> List[str]:
        base = self.root / prefix
        if not base.exists():
            return []
        return sorted(str(p.relative_to(self.root)) for p in base.rglob("*") if p.is_file() and not p.name.endswith(".tmp"))

    def list_metadata(self, prefix: str) -> dict:
        import hashlib
        out = {}
        for key in self.list(prefix):
            data = (self.root / key).read_bytes()
            out[key] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        return out


class R2Store:
    """R2 speaks the S3 API. Needs R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET."""

    def __init__(self, env=os.environ):
        import boto3
        from botocore.config import Config
        self.bucket = env["R2_BUCKET"]
        self.s3 = boto3.client("s3", endpoint_url=f"https://{env['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
                               aws_access_key_id=env["R2_ACCESS_KEY_ID"], aws_secret_access_key=env["R2_SECRET_ACCESS_KEY"],
                               region_name="auto", config=Config(retries={"max_attempts": 5, "mode": "standard"}))

    def get(self, key: str) -> Optional[bytes]:
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None

    def put(self, key: str, data: bytes) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data)

    def put_if_absent(self, key: str, data: bytes) -> bool:
        """Create-only upload using If-None-Match: *. Treats identical existing bytes as success."""
        import hashlib
        from botocore.exceptions import ClientError

        try:
            self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, IfNoneMatch="*")
            return True
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("PreconditionFailed", "ConditionalRequestConflict") or status in (409, 412):
                expected_etag = hashlib.md5(data).hexdigest()
                head = self.s3.head_object(Bucket=self.bucket, Key=key)
                remote_etag = (head.get("ETag") or "").strip('"')
                if remote_etag == expected_etag:
                    return True
                raise FileExistsError(f"{key} already exists in R2 with different bytes (etag {remote_etag} != {expected_etag})") from e
            raise

    def list(self, prefix: str) -> List[str]:
        return sorted(self._list_objects(prefix))

    def list_metadata(self, prefix: str) -> dict:
        """Key -> size and ETag from the same paginated listing; no object downloads."""
        return {
            key: {"size": o.get("Size"), "etag": (o.get("ETag") or "").strip('"')}
            for key, o in self._list_objects(prefix).items()
        }

    def _list_objects(self, prefix: str) -> dict:
        objects, token = {}, None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kw["ContinuationToken"] = token
            r = self.s3.list_objects_v2(**kw)
            for o in r.get("Contents", []):
                objects[o["Key"]] = o
            if not r.get("IsTruncated"):
                return objects
            token = r["NextContinuationToken"]


class S3Store(R2Store):
    """Plain AWS S3 with the caller's own credentials. Used only by the reference probe inside AWS (aws_lambda/)."""

    def __init__(self, bucket: str, region: Optional[str] = None):
        import boto3
        self.bucket = bucket
        self.s3 = boto3.client("s3", region_name=region)


def open_store(local: Optional[str] = None, env=os.environ):
    if local:
        return LocalStore(local)
    if env.get("R2_BUCKET"):
        return R2Store(env)
    raise SystemExit("No storage set: pass --local DIR, or set the R2_* environment variables")


def read_jsonl(data: Optional[bytes]) -> List[dict]:
    return [json.loads(line) for line in (data or b"").decode().splitlines() if line.strip()]


def to_jsonl(records: List[dict]) -> bytes:
    return ("".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in records)).encode()
