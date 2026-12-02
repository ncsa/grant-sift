# Grant Sift on one Docker host

The Helm chart's stack as a `docker compose` project, for a VM with no
Kubernetes, and with its own Keycloak so a fresh host needs nothing else. The
public host name is one variable, `GRANT_SIFT_DOMAIN`; the public URL, the
OAuth callback, Keycloak's address and the Caddy site are all derived from it.

```
browser / MCP client
   │ https://<domain>
   ▼
Caddy ──┬── /auth/* ──► keycloak :8080 ──► keycloak-db (Postgres)
        │               login, self-registration, tokens
        │
        └── /* ───────► oauth2-proxy :4180 ──► app :8080 ──► /data (SQLite)
                        cookie for browsers,   nightly pipeline in-process
                        bearer JWT for /mcp
```

The app is never published to the host. Identity headers are trusted only from
this stack's own network (`GRANT_SIFT_SUBNET`, pinned so the CIDR is known).
Keycloak lives under `/auth` on the same name, so one DNS record covers all of
it.

## Run it

1. Point the domain's DNS at the host (A record, or CNAME to its name).
2. Configure:

   ```bash
   cd docker/compose
   cp .env.example .env                                     # domain and secrets
   cp ../../config/roster.example.yaml config/roster.yaml   # then fill it in
   ```

   In `.env`, set `GRANT_SIFT_DOMAIN` and generate the four secrets
   (`OAUTH2_PROXY_CLIENT_SECRET`, `OAUTH2_PROXY_COOKIE_SECRET`,
   `KEYCLOAK_ADMIN_PASSWORD`, `KEYCLOAK_DB_PASSWORD`); the command is at the top
   of the file.
3. Start it:

   ```bash
   docker compose up -d
   ```

4. Open `https://<domain>`. You land on the Grant Sift realm's login page;
   **Register** makes an account.

## Optional services

`COMPOSE_PROFILES` in `.env` picks them; the default is `caddy,keycloak`.

**`keycloak`**, the bundled Keycloak (+ Postgres). On first start it imports
[keycloak/realm.json](keycloak/realm.json), filled in from `.env`:

- realm `Grant-Sift` (`KEYCLOAK_REALM`), self-registration on, email
  verification off (there is no SMTP for it), brute-force protection on, and an
  empty `grant-sift-users` group for `GRANT_SIFT_AUTH_REQUIRED_GROUP`
- client `grant-sift`, confidential, for oauth2-proxy, its secret from
  `OAUTH2_PROXY_CLIENT_SECRET`, redirect URI `https://<domain>/oauth2/callback`
- client `grant-sift-mcp`, public with PKCE, for Claude Code and Claude Desktop,
  with the audience mapper that lets oauth2-proxy accept its tokens
- a `groups` claim on both

The import runs only while the realm does not exist. After that, change it in
the admin console at `https://<domain>/auth/admin` (user `KEYCLOAK_ADMIN`). The
same goes for a domain change: update the `grant-sift` client's redirect URI
and web origin there.

Leave `keycloak` out to use a Keycloak you already have: set `KEYCLOAK_URL` to
its base URL (the part before `/realms/`), create the two clients there as in
[helm/grant-sift/README.md](../../helm/grant-sift/README.md) (steps 2 and 2b),
and put the `grant-sift` client's secret in `OAUTH2_PROXY_CLIENT_SECRET`.

**`caddy`** takes :80/:443 and gets a Let's Encrypt certificate for the
domain. Leave it out when the host already runs a reverse proxy: oauth2-proxy
is then published on `127.0.0.1:4180` and Keycloak on `127.0.0.1:8081`
(`GRANT_SIFT_BIND`, `GRANT_SIFT_HTTP_PORT`, `KEYCLOAK_HTTP_PORT`).
[Caddyfile.host-example](Caddyfile.host-example) is the block for an existing
Caddy: `/auth/*` to Keycloak, everything else to oauth2-proxy, with
`flush_interval -1` so chat answers stream.

## MCP

Each user adds the server once and logs in through the browser on first use:

```bash
claude mcp add --transport http grant-sift https://<domain>/mcp --client-id grant-sift-mcp --callback-port 33418
```

The callback port must match the redirect URI on `grant-sift-mcp`
(`GRANT_SIFT_MCP_CALLBACK_PORT`, default 33418).

## Configuration

| Variable | Default | |
|---|---|---|
| `GRANT_SIFT_DOMAIN` | required | Public host name |
| `COMPOSE_PROFILES` | `caddy,keycloak` in `.env.example` | Optional services |
| `GRANT_SIFT_PUBLIC_URL` | `https://${GRANT_SIFT_DOMAIN}` | Override for unusual setups |
| `GRANT_SIFT_IMAGE` / `GRANT_SIFT_TAG` | `ghcr.io/ncsa/grant-sift` / `main` | `docker compose build` builds from the repo instead |
| `KEYCLOAK_URL` | `https://${GRANT_SIFT_DOMAIN}/auth` | Set only for an external Keycloak |
| `KEYCLOAK_INTERNAL_URL` | `http://keycloak:8080/auth`, or `KEYCLOAK_URL` when that is set | Where oauth2-proxy fetches tokens and keys |
| `KEYCLOAK_REALM` | `Grant-Sift` | |
| `OAUTH2_PROXY_CLIENT_SECRET` / `_COOKIE_SECRET` | required | |
| `KEYCLOAK_ADMIN_PASSWORD` / `KEYCLOAK_DB_PASSWORD` | required with `keycloak` | Used on first start |
| `GRANT_SIFT_ROSTER_FILE` | `./config/roster.yaml` | Must exist; `up` fails rather than mounting an empty directory |
| `GRANT_SIFT_DAILY_AT` | `04:00` | Empty turns the in-process nightly run off |

oauth2-proxy is given Keycloak's endpoints instead of discovering them. The
browser is sent to the public login URL, while the proxy's own token, key and
userinfo calls go to `KEYCLOAK_INTERNAL_URL`. With the bundled Keycloak that
traffic stays on the stack network, so the host never has to reach its own
public name. Tokens still carry, and are checked against, the public issuer.

Anything else the app reads (`GRANT_SIFT_*` rate limits, timeouts) goes in an
optional `app.env` next to `compose.yaml`. Both `.env` and `app.env` are
gitignored.

Staff, profile or sources files are mounted the same way as the roster, from a
`compose.override.yaml` (gitignored, since it is per-host):

```yaml
services:
  app:
    volumes:
      - ./config/staff.yaml:/app/config/staff.yaml:ro
      - ./config/profile.yaml:/app/config/profile.yaml:ro
```

## Day to day

```bash
docker compose logs -f app
```

```bash
docker compose exec app python run.py status
```

```bash
docker compose pull && docker compose up -d
```

One SQLite file means one writer: don't scale `app`, and don't run `run.py
daily` from a second container while the scheduler is on.

State lives in named volumes: `data` (Grant Sift's database), `keycloak_db`
(users and realm), `caddy_data` (certificates). `docker compose down` keeps
them; `down -v` deletes them.

## Domain

The stack serves the root of whatever `GRANT_SIFT_DOMAIN` names; it does not
run under a path prefix (`https://host/grant-sift/`). To move it to another
name, change `GRANT_SIFT_DOMAIN`, run `docker compose up -d`, and update the
`grant-sift` client's redirect URI and web origin in the Keycloak admin console
(the realm import does not run again). MCP users re-add the server with the new
URL. The data volumes are untouched.
