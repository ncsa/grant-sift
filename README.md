# Grant Sift

Funding calls for a research group, scored for fit. Every night Grant Sift
reads Grants.gov, SAM.gov research announcements, the Illinois Research Board,
36 foundation and corporate-award pages, three sitemap-expanded funders and an
RSS feed. A model scores each open call against the group's profile and its
roster of past collaborators, and the result is served as a dashboard, email
digests, and an MCP server for Claude.

What counts as a fit is yours to define. One profile file says who the
instance is for, what the model scores on, and which digests go out, so each
group gets its own bespoke instance without code changes. The repo ships
profiles for an NCSA research group, the IN-CORE resilience community, and a general
university researcher.

**Docs:** the [wiki](https://github.com/ncsa/grant-sift/wiki) covers how it
works, using it from Claude, deployment, auth, cost, and the roadmap.

## Run it locally

```bash
pip install -r requirements.txt
pre-commit install                          # secret and private-file checks
cp .env.example .env                        # add your Lumen project key
cp config/roster.example.yaml config/roster.yaml
cp config/staff.example.yaml config/staff.yaml   # optional
set -a; source .env; set +a

python run.py daily      # ingest, score, send digests
python run.py serve      # dashboard on http://127.0.0.1:8080
```

The only required secret is `GRANT_SIFT_LLM_API_KEY`. The model gateway
defaults to NCSA Lumen with `gemma-4-31b-it`; set `GRANT_SIFT_LLM_BASE_URL` for
any other OpenAI-compatible gateway. SAM.gov needs `GRANT_SIFT_SAM_API_KEY`.

**Keep private files private.** `config/roster.yaml`, `config/staff.yaml`,
`.env` and `Projects/` name real collaborators, colleagues' addresses and
proposal text. They are gitignored and kept out of the image; the pre-commit
hooks refuse them, and gitleaks scans for keys on every commit and push.

## Deploy

| Where | How |
| --- | --- |
| Kubernetes | [Helm chart](helm/grant-sift/README.md), with Keycloak, oauth2-proxy and optional [Grafana](helm/grant-sift/GRAFANA.md) |
| One VM | [Docker Compose stack](docker/compose/README.md), bringing its own Keycloak, Caddy and Grafana; walk-through on the wiki: [Deploy on a VM](https://github.com/ncsa/grant-sift/wiki/Grant-Sift:-deploy-on-a-VM) |

Set `GRANT_SIFT_DAILY_AT=HH:MM` and `serve` runs the nightly pass in-process.
Without it, run `python run.py daily` from cron (`scripts/daily.sh` loads
`.env` and refuses to overlap itself).

## Commands

```bash
python run.py daily [--limit N]        # one nightly pass (default 400 scored)
python run.py ingest                   # fetch, enrich, store
python run.py assess [--limit N]       # score anything unscored, live calls first
python run.py assess --rematch         # after a roster addition
python run.py assess --rescore-all     # after changing the profile's scoring block
python run.py assess --rescore-fallback  # re-score calls a backup model scored
python run.py status                   # source health, what has gone stale
python run.py serve [--host --port]    # dashboard, API and /mcp
python run.py digest --feed closing-soon [--send]
python run.py feedback gg:349021 down "student training grant, not for us"
python run.py telemetry                # daily rollup for Grafana
```

## How it fits together

```mermaid
flowchart LR
    SRC["config/sources.yaml<br/>+ sources added in the dashboard"] --> ING["ingest<br/>fetch, extract, enrich"]
    ING --> DB[("SQLite")]
    DB --> AS["assess<br/>one model call per call:<br/>score, category, roster match"]
    PR["config/profile.yaml<br/>config/roster.yaml"] --> AS
    AS --> DB
    DB --> API["FastAPI<br/>/api/*"]
    API --> WEB["dashboard"]
    API --> MCP["MCP server<br/>/mcp"]
    DB --> DG["email digests"]
    WEB --> FB["feedback"] --> DB
```

- **Python 3.11, FastAPI, SQLite (WAL).** One process serves the dashboard,
  the REST API and the MCP endpoint, and runs the nightly pass.
- **Dashboard** is plain JavaScript in `web/`, with no build step.
- **Model:** any OpenAI-compatible `/chat/completions` gateway. Scoring runs
  offline in the nightly pass, so the dashboard never waits on the model. Only
  the per-call chat ("Ask") and Idea match call it per request, on the server's
  key or a viewer's own.
- **Sources are pinned, not crawled.** Nothing is fetched unless
  `config/sources.yaml` or a dashboard entry names it, and no keyword filter
  runs before the model: every open call is scored.
- **Auth:** the app does no OIDC itself. It sits behind oauth2-proxy and
  Keycloak and trusts identity headers only from trusted proxy addresses
  (`GRANT_SIFT_AUTH=proxy`). `/mcp` takes Keycloak bearer tokens and is off
  unless auth is on.
- **Everything about the group is configuration.** `config/profile.yaml` holds
  the organisation, the scoring prompt, page wording, digests and filter chips;
  `config/profile.general.yaml` is a field-neutral one.

| Path | What |
| --- | --- |
| `grant_sift/` | `adapters` (sources), `pipeline` (ingest, assess, digests), `llm`, `db`, `server` (API), `mcp_server`, `catalogue`, `auth`, `profile`, `telemetry` |
| `web/` | the dashboard |
| `config/` | sources, profiles, example roster and staff files |
| `scripts/` | nightly wrapper, roster building, source probing and triage |
| `helm/`, `docker/` | Kubernetes chart and the Compose stack |
| `tests/` | `python -m unittest discover -s tests` |
