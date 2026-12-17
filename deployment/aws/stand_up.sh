#!/bin/bash
# Stand up the ASP Lambda stack (deployment/aws/template.yaml) in your own
# account, end to end: stage the layer and function zips into a same-region
# bucket, deploy the stack, print its outputs.
#
# The zips come from one of two places:
#   * LAYER_DIR: a local directory holding layer1.zip and layer2.zip as written
#     by slim/build_slim.sh (default ~/ignore/asp-slim/layers); the function
#     zip is built here from lambda_handler.py by build_function.sh.
#   * DIST_BUCKET/DIST_PREFIX/VERSION: a distribution bucket populated by the
#     release workflow (.github/workflows/lambda-publish.yml), keyed by
#     version; used when LAYER_DIR is empty.
#
# CloudFormation reads Lambda code from a bucket in the stack's own region, so
# ARTIFACT_BUCKET must be in REGION; it is created if it does not exist.
#
# Usage:
#   OUTPUT_BUCKET=my-asp-results ARTIFACT_BUCKET=my-asp-artifacts ./stand_up.sh
#   REGION=us-east-1 CREATE_BUCKET=true OUTPUT_BUCKET=... ARTIFACT_BUCKET=... ./stand_up.sh --yes
#   STACK_NAME=asp-lambda-test EXECUTION_ROLE_NAME=asp-lambda-execution-test \
#     FUNCTION_NAME=asp-stereo-test OUTPUT_BUCKET=... ARTIFACT_BUCKET=... ./stand_up.sh
#   PERMISSIONS_BOUNDARY_ARN=arn:aws:iam::<account>:policy/asp-lambda-boundary \
#     OUTPUT_BUCKET=... ARTIFACT_BUCKET=... ./stand_up.sh   # accounts that require a boundary
#
# Requires: aws CLI v2 (configured; honours AWS_PROFILE), zip, python3.

set -euo pipefail

ASSUME_YES=false
while [ $# -gt 0 ]; do
    case "$1" in
        --yes|-y) ASSUME_YES=true; shift ;;
        *) echo "ERROR: unknown argument '$1' (the script is env-driven; the only flag is --yes)"; exit 2 ;;
    esac
done

run() { echo "+ $(printf '%q ' "$@")"; "$@"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_STACK_NAME="asp-lambda"
DEFAULT_EXECUTION_ROLE_NAME="asp-lambda-execution"

REGION="${REGION:-us-east-1}"
STACK_NAME="${STACK_NAME:-$DEFAULT_STACK_NAME}"
FUNCTION_NAME="${FUNCTION_NAME:-asp-stereo}"
EXECUTION_ROLE_NAME="${EXECUTION_ROLE_NAME:-$DEFAULT_EXECUTION_ROLE_NAME}"
PERMISSIONS_BOUNDARY_ARN="${PERMISSIONS_BOUNDARY_ARN:-}"   # optional, see template.yaml
OUTPUT_BUCKET="${OUTPUT_BUCKET:?Set OUTPUT_BUCKET to the bucket where job outputs go}"
CREATE_BUCKET="${CREATE_BUCKET:-false}"
ARTIFACT_BUCKET="${ARTIFACT_BUCKET:?Set ARTIFACT_BUCKET to a bucket (in REGION) for the layer and function zips}"
MEMORY_MB="${MEMORY_MB:-10240}"
TMP_MB="${TMP_MB:-10240}"
IMAGERY_BUCKET="${IMAGERY_BUCKET:-spacenet-dataset}"
DEM_BUCKET="${DEM_BUCKET:-copernicus-dem-30m}"

LAYER_DIR="${LAYER_DIR:-$HOME/ignore/asp-slim/layers}"
DIST_BUCKET="${DIST_BUCKET:-}"
DIST_PREFIX="${DIST_PREFIX:-}"
VERSION="${VERSION:-}"

# IAM role names are account-scoped: a second stack must name its own role.
if [ "$STACK_NAME" != "$DEFAULT_STACK_NAME" ] && \
   [ "$EXECUTION_ROLE_NAME" = "$DEFAULT_EXECUTION_ROLE_NAME" ]; then
    echo "ERROR: STACK_NAME='$STACK_NAME' is a second stack, but EXECUTION_ROLE_NAME is still"
    echo "       the default '$DEFAULT_EXECUTION_ROLE_NAME'. Pass e.g. EXECUTION_ROLE_NAME=${DEFAULT_EXECUTION_ROLE_NAME}-test"
    exit 2
fi

FUNC_ZIP="lambda_function_arm64_py313.zip"
TMPDIR="$(mktemp -d)"; trap 'rm -rf "$TMPDIR"' EXIT

# Resolve the zips.
if [ -s "$LAYER_DIR/layer1.zip" ] && [ -s "$LAYER_DIR/layer2.zip" ]; then
    SOURCE="local: $LAYER_DIR"
    cp "$LAYER_DIR/layer1.zip" "$LAYER_DIR/layer2.zip" "$TMPDIR/"
    "$SCRIPT_DIR/build_function.sh" "$TMPDIR/$FUNC_ZIP"
    VERSION="${VERSION:-$(git -C "$SCRIPT_DIR" describe --tags --always --dirty 2>/dev/null || date +%Y%m%d)}"
elif [ -n "$DIST_BUCKET" ]; then
    if [ -z "$VERSION" ]; then
        VERSION="$(aws s3 cp "s3://$DIST_BUCKET/${DIST_PREFIX:+$DIST_PREFIX/}versions.json" - 2>/dev/null \
            | python3 -c 'import json,sys; print(json.load(sys.stdin)["latest"])')"
        [ -z "$VERSION" ] && { echo "ERROR: could not read 'latest' from s3://$DIST_BUCKET/${DIST_PREFIX:+$DIST_PREFIX/}versions.json"; exit 1; }
    fi
    SOURCE="s3://$DIST_BUCKET/${DIST_PREFIX:+$DIST_PREFIX/}$VERSION"
    for z in layer1.zip layer2.zip "$FUNC_ZIP"; do
        run aws s3 cp "$SOURCE/$z" "$TMPDIR/$z"
    done
else
    echo "ERROR: no zips: LAYER_DIR='$LAYER_DIR' has no layer1.zip/layer2.zip and DIST_BUCKET is unset."
    echo "       Build them with slim/build_slim.sh (see slim/NOTES.md) or set DIST_BUCKET."
    exit 1
fi

# The unzipped total of everything the function loads must stay under
# Lambda's limit; check before touching AWS.
python3 - "$TMPDIR" <<'PY'
import os, sys, zipfile
d = sys.argv[1]; total = 0
for z in sorted(os.listdir(d)):
    s = sum(i.file_size for i in zipfile.ZipFile(os.path.join(d, z)).infolist())
    total += s; print(f"  {z:36s} {s/2**20:8.1f} MiB unzipped")
print(f"  {'total':36s} {total/2**20:8.1f} MiB of 250 MiB")
sys.exit(0 if total <= 262144000 else 1)
PY

echo ""
echo "Resolved deployment:"
echo "  version:   $VERSION ($SOURCE)"
echo "  stack:     $STACK_NAME ($REGION)"
echo "  function:  $FUNCTION_NAME, $MEMORY_MB MB memory, $TMP_MB MB /tmp"
echo "  role:      $EXECUTION_ROLE_NAME${PERMISSIONS_BOUNDARY_ARN:+ (boundary $PERMISSIONS_BOUNDARY_ARN)}"
echo "  artifacts: s3://$ARTIFACT_BUCKET/$VERSION/"
echo "  outputs:   s3://$OUTPUT_BUCKET (create: $CREATE_BUCKET)"
echo "  inputs:    s3://$IMAGERY_BUCKET, s3://$DEM_BUCKET (read)"
if [ "$ASSUME_YES" != "true" ]; then
    read -r -p "Proceed with deploy? [y/N] " REPLY || REPLY=""
    case "$REPLY" in [Yy]|[Yy][Ee][Ss]) ;; *) echo "Aborted (pass --yes to skip this prompt)."; exit 1 ;; esac
fi

# Artifact bucket in the stack's region.
if ! aws s3api head-bucket --bucket "$ARTIFACT_BUCKET" --region "$REGION" 2>/dev/null; then
    echo "Creating artifact bucket s3://$ARTIFACT_BUCKET in $REGION"
    if [ "$REGION" = "us-east-1" ]; then
        run aws s3api create-bucket --bucket "$ARTIFACT_BUCKET" --region "$REGION"
    else
        run aws s3api create-bucket --bucket "$ARTIFACT_BUCKET" --region "$REGION" \
            --create-bucket-configuration "LocationConstraint=$REGION"
    fi
    run aws s3api put-public-access-block --bucket "$ARTIFACT_BUCKET" --region "$REGION" \
        --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
fi
for z in layer1.zip layer2.zip "$FUNC_ZIP"; do
    run aws s3 cp "$TMPDIR/$z" "s3://$ARTIFACT_BUCKET/$VERSION/$z" --region "$REGION"
done

echo "Deploying stack $STACK_NAME..."
run aws cloudformation deploy \
    --template-file "$SCRIPT_DIR/template.yaml" \
    --stack-name "$STACK_NAME" \
    --region "$REGION" \
    --capabilities CAPABILITY_NAMED_IAM \
    --parameter-overrides \
        FunctionName="$FUNCTION_NAME" \
        ArtifactBucket="$ARTIFACT_BUCKET" \
        Layer1S3Key="$VERSION/layer1.zip" \
        Layer2S3Key="$VERSION/layer2.zip" \
        FunctionS3Key="$VERSION/$FUNC_ZIP" \
        OutputBucketName="$OUTPUT_BUCKET" \
        CreateOutputBucket="$CREATE_BUCKET" \
        ImageryBucket="$IMAGERY_BUCKET" \
        DemBucket="$DEM_BUCKET" \
        ExecutionRoleName="$EXECUTION_ROLE_NAME" \
        PermissionsBoundaryArn="$PERMISSIONS_BOUNDARY_ARN" \
        MemorySize="$MEMORY_MB" \
        EphemeralStorageMb="$TMP_MB"

echo ""
run aws cloudformation describe-stacks --stack-name "$STACK_NAME" --region "$REGION" \
    --query 'Stacks[0].Outputs' --output table
echo ""
echo "Done. Stack '$STACK_NAME' in $REGION. Try: python3 $SCRIPT_DIR/invoke.py --help"
