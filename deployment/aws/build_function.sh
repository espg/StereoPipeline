#!/bin/bash
# Zip the function code (lambda_handler.py only; boto3 comes with the Lambda
# Python runtime and everything else is in the ASP layers).
#
# usage: build_function.sh [OUT_ZIP]   (default deployment/builds/lambda_function_arm64_py313.zip)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="${1:-$HERE/../builds/lambda_function_arm64_py313.zip}"
mkdir -p "$(dirname "$OUT")"
rm -f "$OUT"
( cd "$HERE" && zip -q -X "$OUT" lambda_handler.py )
echo "function zip: $OUT ($(stat -f %z "$OUT" 2>/dev/null || stat -c %s "$OUT") bytes)"
