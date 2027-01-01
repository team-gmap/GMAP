#!/usr/bin/env bash
# Build the web page and put it online: upload out/ to S3, then clear CloudFront's cache.
# Run from frontend/, with AWS_PROFILE set:  bash scripts/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

# Everything comes from Terraform, so the page always matches the environment it is uploaded to.
infra=../backend/infra
bucket=$(terraform -chdir="$infra" output -raw web_bucket)
distribution_id=$(terraform -chdir="$infra" output -raw web_distribution_id)
web_url=$(terraform -chdir="$infra" output -raw web_url)
NEXT_PUBLIC_USER_POOL_ID=$(terraform -chdir="$infra" output -raw user_pool_id)
NEXT_PUBLIC_USER_POOL_CLIENT_ID=$(terraform -chdir="$infra" output -raw user_pool_client_id)

# `next build` writes these two into the page. They win over .env.local.
export NEXT_PUBLIC_USER_POOL_ID NEXT_PUBLIC_USER_POOL_CLIENT_ID
npm run build

# max-age=0: browsers ask for a newer version every time. s-maxage: CloudFront keeps its copy for a day.
# --delete: remove files that the new build no longer has.
aws s3 sync out "s3://$bucket" --delete --no-progress --cache-control "public, max-age=0, s-maxage=86400"

# MSYS_NO_PATHCONV: without it, Git Bash on Windows turns "/*" into a Windows path.
MSYS_NO_PATHCONV=1 aws cloudfront create-invalidation --distribution-id "$distribution_id" --paths "/*" \
  --query Invalidation.Status --output text

echo "deployed to $web_url (the new version shows up in a minute or two)"
