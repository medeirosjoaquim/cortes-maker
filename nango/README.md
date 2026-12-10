# Self-hosted Nango (local, free)

Handles the Google OAuth flow for the YouTube channel and keeps the access
token fresh. The upload itself goes straight to Google (`youtube-uploader/`).

## What runs here

`docker compose up -d` starts:

| container | port | notes |
|---|---|---|
| `nango-server` | 127.0.0.1:3003 | API + dashboard (basic auth, see `.env`) |
|                 | 127.0.0.1:3009 | Connect UI (the OAuth link opens here) |
| `nango-db` | — | Postgres 16, data in `nango-data/` (gitignored) |
| `nango-redis` | — | cache |

Bound to 127.0.0.1 only. Secrets (DB password, `NANGO_ENCRYPTION_KEY`,
dashboard basic auth, `NANGO_ADMIN_KEY`) were generated once into `.env`
(gitignored) with `openssl rand`.

## Setup performed (2026-12-10)

1. `providers/providers.yaml` — upstream catalog from
   `NangoHQ/nango@master` with one patch applied (`youtube-scope.patch`):
   the `youtube` template now carries our exact OAuth scopes
   (`youtube.upload`, `youtube.force-ssl`) because Nango 0.72 has no
   per-integration scopes field. Re-apply after downloading a fresh catalog:
   `patch providers/providers.yaml < youtube-scope.patch`.
2. Integration `youtube` created via REST (Bearer = dev env secret key):
   `POST :3003/integrations {unique_key:"youtube", provider:"youtube",
   credentials:{type:"OAUTH2", client_id, client_secret}}`.
3. The Google OAuth client lives in project `cortesfatiados`
   (`nango/google-oauth-client.json`, gitignored): Web application,
   redirect `http://localhost:3003/oauth/callback`.

## Dev secret key (API key for the SDK / uploader `.env`)

The dashboard's API-keys page needs an account; locally we read the key the
server generated straight from the DB:

```bash
docker exec nango-db psql -U nango -d nango -t -A \
  -c "SELECT secret_key FROM _nango_environments WHERE name='dev';"
```

That UUID is the `NANGO_API_KEY` in `youtube-uploader/.env`, together with
`NANGO_HOST=http://localhost:3003`.

## Connecting a channel

`npm run yt -- connect` (in `youtube-uploader/`) prints a Connect-UI link.
Self-hosted quirk: the served UI defaults its API to `https://api.nango.dev`,
so append the local API URL before opening it:

```
http://localhost:3009/?session_token=<token>&apiURL=http%3A%2F%2Flocalhost%3A3003
```

Then pick the `CortesFatiadosBR` brand account in Google's chooser.

## Migrating to a free-tier GCP VM later

The compose file runs on an `e2-micro` (1 GB RAM) only if tuned (small
postgres/redis limits, no elasticsearch); the OAuth client redirect must be
updated to the VM's HTTPS URL (`NANGO_SERVER_URL`), and Google requires https
for non-localhost redirects — put Caddy or a Load Balancer cert in front.
