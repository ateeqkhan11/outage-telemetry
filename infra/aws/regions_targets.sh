#!/usr/bin/env bash
# AWS CloudShell script to create the 4 read-only probe targets (S3, DynamoDB, Lambda, plus scoped EC2
# DescribeInstances IAM permission; STS requires no resource) in additional regions (default: us-west-2 eu-west-1).
#
# DO NOT RUN YET unless:
#   1. Private nimbus-app also filters records by signed `target` region (branch mike_region_filter).
#   2. us-east-1 has completed its clean-data baseline.
#   3. No probe trigger depends on us-west-2, and a reference probe outside us-west-2 exists before judging us-west-2.
#
# Usage (in AWS CloudShell, signed into a company's test account):
#   EXPECTED_ACCOUNT=123456789012 bash infra/aws/regions_targets.sh
#   EXPECTED_ACCOUNT=123456789012 REGIONS="us-west-2 eu-west-1" bash infra/aws/regions_targets.sh
set -euo pipefail
export AWS_PAGER=""

if [ -z "${EXPECTED_ACCOUNT:-}" ]; then
  echo "ERROR: EXPECTED_ACCOUNT must be set to the 12-digit target AWS account ID before running this script." >&2
  exit 1
fi
REGIONS="${REGIONS:-us-west-2 eu-west-1}"
IAM_USER="${IAM_USER:-outage-probe}"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
if [ "$ACCOUNT" != "$EXPECTED_ACCOUNT" ]; then
  echo "ERROR: Signed into AWS account $ACCOUNT, but EXPECTED_ACCOUNT is $EXPECTED_ACCOUNT. Aborting." >&2
  exit 1
fi
TAG="Key=project,Value=outage-probe"

say() { printf '\n== %s\n' "$*"; }
exists() { "$@" >/dev/null 2>&1; }

echo "Account $ACCOUNT | IAM user: $IAM_USER | Regions: $REGIONS"

say "Ensuring shared Lambda execution role and IAM probe user exist"
if ! exists aws iam get-role --role-name outage-probe-lambda; then
  aws iam create-role --role-name outage-probe-lambda --tags "$TAG" --assume-role-policy-document \
    '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}' >/dev/null
  aws iam attach-role-policy --role-name outage-probe-lambda \
    --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
  echo "Waiting 15 s for IAM role propagation..."; sleep 15
fi
exists aws iam get-user --user-name "$IAM_USER" || aws iam create-user --user-name "$IAM_USER" --tags "$TAG" >/dev/null

for REGION in $REGIONS; do
  if [ "$REGION" = "us-east-1" ]; then
    echo "Skipping us-east-1 (use infra/aws/setup.sh for us-east-1)."
    continue
  fi
  BUCKET="outage-probe-${ACCOUNT}-${REGION}"
  ENV_SUFFIX=$(echo "$REGION" | tr '[:lower:]-' '[:upper:]_')

  say "Region $REGION: S3 bucket $BUCKET and probe.txt"
  if ! exists aws s3api head-bucket --bucket "$BUCKET" --region "$REGION"; then
    aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
      --create-bucket-configuration "LocationConstraint=$REGION" >/dev/null
  fi
  aws s3api put-public-access-block --bucket "$BUCKET" --region "$REGION" \
    --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  aws s3api put-bucket-tagging --bucket "$BUCKET" --region "$REGION" --tagging "TagSet=[{$TAG}]"
  echo probe | aws s3 cp - "s3://$BUCKET/probe.txt" --region "$REGION" >/dev/null

  say "Region $REGION: DynamoDB table outage-probe and one item"
  if ! exists aws dynamodb describe-table --table-name outage-probe --region "$REGION"; then
    aws dynamodb create-table --region "$REGION" --table-name outage-probe --billing-mode PAY_PER_REQUEST \
      --attribute-definitions AttributeName=pk,AttributeType=S --key-schema AttributeName=pk,KeyType=HASH \
      --tags "$TAG" >/dev/null
    aws dynamodb wait table-exists --region "$REGION" --table-name outage-probe
  fi
  aws dynamodb put-item --region "$REGION" --table-name outage-probe --item '{"pk": {"S": "probe"}}'

  say "Region $REGION: Lambda function outage-probe-hello"
  if ! exists aws lambda get-function --region "$REGION" --function-name outage-probe-hello; then
    tmp=$(mktemp -d)
    printf 'def handler(event, context):\n    return {"ok": True}\n' > "$tmp/hello.py"
    (cd "$tmp" && zip -q hello.zip hello.py)
    aws lambda create-function --region "$REGION" --function-name outage-probe-hello \
      --runtime python3.12 --handler hello.handler \
      --role "arn:aws:iam::$ACCOUNT:role/outage-probe-lambda" \
      --zip-file "fileb://$tmp/hello.zip" --memory-size 128 --timeout 3 --tags project=outage-probe >/dev/null
    aws lambda wait function-active-v2 --region "$REGION" --function-name outage-probe-hello
    rm -rf "$tmp"
  fi

  say "Region $REGION: Scoped read-only IAM policy probe-only-$REGION on user $IAM_USER"
  cat > "/tmp/probe-policy-${REGION}.json" <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {"Sid": "ReadProbeObject", "Effect": "Allow", "Action": "s3:GetObject",
     "Resource": "arn:aws:s3:::$BUCKET/probe.txt"},
    {"Sid": "ReadProbeItem", "Effect": "Allow", "Action": "dynamodb:GetItem",
     "Resource": "arn:aws:dynamodb:$REGION:$ACCOUNT:table/outage-probe"},
    {"Sid": "InvokeHello", "Effect": "Allow", "Action": "lambda:InvokeFunction",
     "Resource": "arn:aws:lambda:$REGION:$ACCOUNT:function:outage-probe-hello"},
    {"Sid": "DescribeInstancesScopedToRegion", "Effect": "Allow", "Action": "ec2:DescribeInstances",
     "Resource": "*", "Condition": {"StringEquals": {"aws:RequestedRegion": "$REGION"}}}
  ]
}
EOF
  aws iam put-user-policy --user-name "$IAM_USER" --policy-name "probe-only-$REGION" \
    --policy-document "file:///tmp/probe-policy-${REGION}.json"

  echo "Region $REGION ready. When enabling multi-region later, set:"
  echo "  PROBE_BUCKET_${ENV_SUFFIX}=$BUCKET"
done

say "All requested regions provisioned (PROBE_REGIONS remains us-east-1 until explicitly enabled)."
