#!/usr/bin/env bash
# Deploy one environment on the VPS: pull the GHCR images, migrate, roll the services.
#   ./deploy.sh prod            # IMAGE_TAG from /srv/eximflow/prod/.env (main)
#   ./deploy.sh staging
#   ./deploy.sh prod main-1a2b3c4    # pin (or roll back to) one build
#   SKIP_PULL=1 ./deploy.sh staging  # use images already loaded on the server (docker load), no GHCR pull
# Runs as the deploy user from /srv/eximflow/kit (this folder, copied without the source).
set -euo pipefail

env="${1:?usage: deploy.sh prod|staging [image-tag]}"
case "$env" in prod|staging) ;; *) echo "unknown environment: $env" >&2; exit 2 ;; esac
dir="/srv/eximflow/$env"
kit="$(cd "$(dirname "$0")" && pwd)"
for f in .env .env.app .env.web; do [ -f "$dir/$f" ] || { echo "missing $dir/$f" >&2; exit 1; }; done

# compose resolves env_file paths relative to the compose file: link this env's files in.
ln -sf "$dir/.env.app" "$kit/.env.app"
ln -sf "$dir/.env.web" "$kit/.env.web"

export COMPOSE_PROJECT_NAME="eximflow-$env"
[ -n "${2:-}" ] && export IMAGE_TAG="$2"
dc() { docker compose --env-file "$dir/.env" -f "$kit/compose.yml" "$@"; }

if [ -n "${SKIP_PULL:-}" ]; then
  echo "== pull skipped (SKIP_PULL): using local images"
  pull=(--pull never)
else
  echo "== pull"
  dc --profile migrate pull --quiet
  pull=()
fi
echo "== data services"
dc up -d --wait "${pull[@]}" postgres redis qdrant rustfs
echo "== bucket"
# The app only creates its bucket when fakes are allowed (local dev); in production it must exist first.
dc --profile migrate run --rm --no-deps "${pull[@]}" migrate python -c '
import os, boto3
s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT_URL"], region_name=os.environ.get("S3_REGION", "us-east-1"),
                  aws_access_key_id=os.environ["S3_ACCESS_KEY"], aws_secret_access_key=os.environ["S3_SECRET_KEY"])
bucket = os.environ["S3_BUCKET"]
names = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
if bucket not in names:
    s3.create_bucket(Bucket=bucket)
print("bucket", bucket, "ok" if bucket in names else "created")
'
echo "== migrate"
dc --profile migrate run --rm "${pull[@]}" migrate
echo "== app"
dc up -d --remove-orphans "${pull[@]}" api worker worker-ai-heavy beat web
dc up -d --wait --wait-timeout 180 "${pull[@]}" api web
dc ps --format 'table {{.Service}}\t{{.Status}}\t{{.Image}}'
docker image prune -f >/dev/null
echo "== done: $env"
