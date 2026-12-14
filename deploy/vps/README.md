# deploy/vps: EximFlow on one VPS

The free-beta home of EximFlow: one Hostinger VPS (8 vCPU, 32 GB, Ubuntu 26.04) runs **production
and staging side by side** with Docker Compose. AWS cells (ADR 0069, `deploy/terraform/`) come
later; the images are the same.

```
Cloudflare (proxied, Full strict) ──443──> host nginx ──127.0.0.1──> compose project
  app / api.eximflow.online                 nginx-eximflow.conf     eximflow-prod    :3000 web  :8000 api
  staging-app / staging-api                                         eximflow-staging :3100 web  :8100 api
```

- **Images** come from GHCR (`ghcr.io/eximflow/eximflow-backend|frontend`), built by
  `.github/workflows/images.yml` in each repo on push to `stage` (`:stage`) and `main` (`:main`).
  The server holds no source code and no GitHub key that can read it.
- **Ports**: every container port is bound to `127.0.0.1`. Docker bypasses ufw, so this is what
  keeps Postgres, Redis, Qdrant and RustFS off the internet. ufw allows 22, and 80/443 from
  Cloudflare's ranges only.
- **TLS**: Cloudflare Origin CA certificate in `/etc/ssl/eximflow/` (valid to 2041). A Cloudflare
  configuration rule sets SSL Full (strict) for the four hostnames only.

## Layout on the server

```
/srv/eximflow/kit/                 this folder (compose.yml, scripts, postgres/, nginx conf)
/srv/eximflow/prod/.env            infra + sizing          (env.example)
/srv/eximflow/prod/.env.app        backend runtime config  (env.app.example)
/srv/eximflow/prod/.env.web        frontend runtime secret (env.web.example)
/srv/eximflow/staging/...          the same three files for staging
/srv/eximflow/backup.env           off-box backup bucket + write-only key
```

Every file under `/srv/eximflow/*/` is `chmod 600`, owned by `deploy`.

## First setup

1. Copy the kit: `rsync -a deploy/vps/ deploy@<host>:/srv/eximflow/kit/`
2. GHCR login once, with a classic token that has `read:packages` only:
   `echo <token> | docker login ghcr.io -u <github-user> --password-stdin`
3. Fill the three env files per environment from the examples. Passwords: `openssl rand -hex 24`.
   `FIELD_ENCRYPTION_KEYS`: see `.env.example` in the repo root for the format.
4. nginx: `sudo cp nginx-eximflow.conf /etc/nginx/sites-available/eximflow && sudo nginx -t && sudo systemctl reload nginx`
5. Deploy: `/srv/eximflow/kit/deploy.sh staging`, check it, then `/srv/eximflow/kit/deploy.sh prod`.

The API and workers refuse to start while any production setting is unsafe and list every
problem at once (`app/core/production_checks.py`); read them with
`docker compose -p eximflow-prod logs api`.

## Deploy, roll back

```bash
/srv/eximflow/kit/deploy.sh prod                 # latest :main
/srv/eximflow/kit/deploy.sh prod main-1a2b3c4    # one build (roll back = an older sha tag)
```

`deploy.sh` pulls, starts the data services, creates the documents bucket in RustFS if it is missing, runs `migrate` (alembic + reference data), then rolls
api, workers, beat and web and waits for their health checks. Migrations only move forward: to
roll back across a migration, restore a backup instead.

The staging api needs `API_MEM=2g`: with 1 GB it sits at its limit after the first sign-ins.

**Images built elsewhere** (GHCR or CI unavailable, or an urgent fix that should not wait for CI):
build `linux/amd64` with the same `--build-arg`s as `.github/workflows/images.yml`, stream it to the
server and deploy without pulling:

```bash
docker save ghcr.io/eximflow/eximflow-frontend:stage | gzip -1 | ssh deploy@<server> 'gunzip | docker load'
ssh deploy@<server> 'SKIP_PULL=1 /srv/eximflow/kit/deploy.sh staging'
```

The next ordinary `deploy.sh` pulls from GHCR again and replaces it, so get the fix merged too.
Always pass the project (`-p eximflow-<env>`, which `deploy.sh` sets) to any manual
`docker compose` call: without it compose names the project after the folder (`kit`) and starts
a second copy that collides on the ports.

**Reverse proxy.** `nginx-eximflow.conf` serves all four hosts. Until production's first deploy,
keep its `app`/`api` server blocks pointing at the placeholder and proxy only the staging hosts.

## Backups

`backup.sh prod` writes a `pg_dump`, the WAL archive (point-in-time recovery between dumps) and a
tarball of the documents volume to an S3-compatible bucket (AWS S3 or Cloudflare R2). Cron, as
`deploy`:

```
30 21 * * * /srv/eximflow/kit/backup.sh prod    >> /srv/eximflow/backup-prod.log 2>&1   # 03:00 IST
0  22 * * 0 /srv/eximflow/kit/backup.sh staging >> /srv/eximflow/backup-staging.log 2>&1
```

Retention is the bucket's lifecycle rule (suggested: 35 days). **Test a restore** after the first
backup and after any Postgres upgrade:
`pg_restore -U postgres -d <scratch db> --no-owner eximflow-<stamp>.dump` into a throwaway
container, then point a staging api at it and call `/api/v1/readyz`.

## Sizing (8 vCPU / 32 GB)

| | production | staging |
|---|---|---|
| Postgres | 6 GB (shared_buffers 2 GB) | 1 GB |
| api / worker / ai-heavy | 3 / 3 / 3 GB | 2 / 1 / 1 GB |
| web, Qdrant, Redis, RustFS, beat | 1.5, 2, 1, 1, 0.5 GB | about 2 GB |
| total limit | about 21 GB | about 7 GB |

Side projects on the same box get their own compose project, network, database and `mem_limit`,
and never mount the Docker socket.

### Private downloads

The nginx location assumes the default bucket `eximflow`. Match the bucket in the
location if customized. Set `RUSTFS_DOWNLOAD_PORT` in each .env (9000 production,
9100 staging) before recreating RustFS. Verify the ports bind only to loopback.
Install the nginx config, run `nginx -t`, reload nginx and disable edge caching for
`/eximflow/tenants/*`. Then set `S3_DOWNLOAD_ORIGIN` in .env.app to that environment's
HTTPS API origin and recreate the API and workers. Keep S3_ENDPOINT_URL internal.
Verify a new signed download against its uploaded bytes. Unsigned, modified and
expired URLs must fail. Removing S3_DOWNLOAD_ORIGIN restores direct signed URLs.
