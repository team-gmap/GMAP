#!/usr/bin/env bash
# Package src/gmap and its dependencies into infra/build/lambda.zip, which Terraform deploys.
# Run from backend/ (before terraform plan / apply):  bash scripts/build_lambda.sh
# infra/build/ is git-ignored.
set -euo pipefail
cd "$(dirname "$0")/.."

out=infra/build
rm -rf "$out" && mkdir -p "$out/pkg"
uv export --quiet --no-dev --no-emit-project --no-hashes -o "$out/requirements.txt"
# Lambda runs Linux on x86_64 whatever machine this is: fetch wheels for that, not for this laptop.
uv pip install --quiet -r "$out/requirements.txt" --target "$out/pkg" \
  --python-version 3.14 --python-platform x86_64-manylinux2014 --only-binary :all:
cp -r src/gmap "$out/pkg/"
find "$out/pkg" -name __pycache__ -type d -prune -exec rm -rf {} +
(cd "$out/pkg" && uv run --quiet python -m zipfile -c ../lambda.zip .)
echo "built $out/lambda.zip ($(du -h "$out/lambda.zip" | cut -f1))"
