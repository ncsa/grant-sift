# Grant Sift

Funding signal for a research software group. It reads Grants.gov, 36 foundation
and corporate-award pages, three sitemap-expanded funders and an RSS feed, scores
each call for RSE relevance against a roster of past collaborators, and puts the
result in a dashboard and a set of email digests.

The point is not to find the obvious cyberinfrastructure calls. Everyone sees
those, which is why they are crowded. It is to find the domain solicitation
with a software or data-management requirement buried inside it, where a PI
will need a partner and does not yet know it.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env          # then add your Lumen project key
cp config/roster.example.yaml config/roster.yaml            # collaborators and leads (gitignored)
cp config/staff.example.yaml config/staff.yaml   # optional: your staff's addresses
set -a; source .env; set +a

python run.py daily           # ingest, assess, digest
python run.py serve           # dashboard on http://127.0.0.1:8080
```

The gateway defaults to NCSA Lumen with `gemma-4-31b-it`, so the key is the
only required secret. Override `GRANT_SIFT_LLM_BASE_URL` for any other
OpenAI-compatible gateway.

`config/roster.yaml` and `config/staff.yaml` are **not in git** — between
them they name real collaborators, their relationship status, and colleagues'
email addresses. `Projects/` is ignored too: it holds real proposal text and
must never reach a commit or a container image. Only the `.example.yaml` files
are tracked. Copy them, edit them, and keep them local (or mount them in Kubernetes
as ConfigMaps). If this repo was ever public or shared with the real files
committed, scrub history before relying on “gitignored now” — old commits still
contain them.

Install the commit and push hooks once per clone:

```bash
pre-commit install
```

On each commit, [gitleaks](https://github.com/gitleaks/gitleaks) scans the
staged changes for keys and passwords, and a path check refuses `.env` files,
the roster and staff files, `Projects/`, databases and key files, including
ones forced past `.gitignore` with `git add -f`. On each push, gitleaks scans
every commit the remote does not have yet, so a commit made with `--no-verify`
is still caught before it leaves the machine. A reviewed false positive goes in
`.gitleaksignore` by fingerprint. Scan the whole history with
`gitleaks git --redact --log-opts="--all" .`.

### Profile: who this deployment is for

Nothing about the group is written in code. `config/profile.yaml` holds the
organisation (name, sign-in email domain, crawler contact),
the scoring prompt (who the group is, categories, score guide, axes, and what
the score is called), the page wording and the Ask prompt's group description,
the email digests, and the "Call type" chips. The shipped file is the NCSA RSE
group; `config/profile.general.yaml` is a field-neutral one for any university
researcher.

Two kinds of setting, with different costs:

- **`scoring:`** is what the model judges each call on. Score, category and
  axes are stored per call, so changing it means re-scoring:
  `python run.py assess --rescore-all` requeues every open call (old scores
  stay visible until replaced), then each `assess` or nightly run works through
  `--limit` of them. The default profile rebuilds the RSE prompt byte for byte
  (`tests/fixtures/assess_system_rse.txt`), so that instance's scores stay valid.
- **Everything else** is rules and wording over what is already stored. Change
  freely; no re-scoring and no database change. Digests and chips are rules
  over `category`, `score`, `source`, `deadline` and `match_name`:

```yaml
digests:
  - id: ci-programs                 # subscriptions are stored under this id
    label: CI / research-software programs
    category: [ci_program]          # must be a scoring category
    min_score: 60
```

Deployment settings stay Helm values (`config:` in `helm/grant-sift/values.yaml`),
not profile: the AI gateway (`GRANT_SIFT_LLM_BASE_URL`, and `GRANT_SIFT_LLM_NAME`
for what the page calls it, "NCSA Lumen"; it is also offered first for a
viewer's own key) and the digest sender (`GRANT_SIFT_FROM`).

Roster entries name the people on our side who know a party in `our_contact`
(formerly `ncsa_contact`, still read; `scripts/build_roster.py` rewrites it).

Rule keys: `category`, `source`, `exclude_source`, `min_score`,
`deadline_within_days`, `has_match`. An unknown key, a category the scorer
never assigns, or a duplicate id stops the app at start-up rather than
silently matching everything or nothing. Set `GRANT_SIFT_PROFILE` to use
another file; restart to pick up an edit.

**A sibling instance** (another department, or no field at all) is a separate
Helm release with its own database, roster and profile:

```bash
kubectl create namespace grant-sift-general
kubectl -n grant-sift-general create configmap grant-sift-profile \
  --from-file=profile.yaml=config/profile.general.yaml
# values: profile.existingConfigMap: grant-sift-profile, its own ingress host,
# roster ConfigMap and secrets; then helm upgrade --install as below.
```

Without Kubernetes, the same stack runs under Docker Compose on one host, with
its own Keycloak and Caddy if the host has none:
[docker/compose/README.md](docker/compose/README.md).

To skip re-crawling, seed its database from a copy of an existing one with the
group's own state removed, then re-score:

```sql
DELETE FROM assessments; DELETE FROM feedback; DELETE FROM roster_entries;
DELETE FROM subscribers; DELETE FROM sent_log;
```

## Commands

```bash
python run.py daily [--limit N]     # one nightly pass, assesses N records (default 400)
python run.py ingest                # fetch, enrich, store
python run.py assess [--limit N]    # score anything unassessed, live calls first
python run.py assess --rematch      # clear no-match assessments first, after a roster addition
python run.py assess --backfill-axes # re-score rows predating summary/axes/facts (a full pass)
python run.py status                # what ran, what has gone stale
python run.py serve [--host --port] # dashboard, feedback and chat
python run.py digest --feed closing-soon --send
python run.py feedback gg:349021 down "student training grant, not for us"
```

Subscribe to digests in the dashboard (**Personalize → Email digests**). Nightly
`daily` emails feeds when `GRANT_SIFT_SMTP_HOST` is set (campus relay:
[KB 47888](https://answers.uillinois.edu/illinois/47888)).

Nightly, via `scripts/daily.sh`, which loads `.env` and refuses to overlap
itself:

```
0 6 * * *  /srv/grant-sift/scripts/daily.sh >> /srv/grant-sift/run.log 2>&1
```

## How it works

```mermaid
flowchart TD
    SRC["config/sources.yaml<br/>reviewed baseline"] --> SL
    SRC2["source_entries<br/>added in the dashboard"] --> SL
    SL{{"source list<br/>merged at ingest, deduplicated on URL"}}
    SL --> A1
    SL --> A3
    SL --> A4
    SL --> A5
    A1["Grants.gov search2<br/>every open call, paged"] --> E
    A3["RSS feed"] --> S
    A4["foundation pages<br/>stripped to text"] --> X
    A5["sitemap rules<br/>one pinned sitemap,<br/>expanded to call pages"] --> X
    X["EXTRACT<br/>model lists the open calls"] --> S[("SQLite")]
    E["ENRICH<br/>per-call detail fetch:<br/>description, award, deadline"] --> S
    S --> AS["ASSESS<br/>one call per record:<br/>score, category, roster match"]
    R1["config/roster.yaml<br/>parties, projects optional"] --> AS
    R2["roster_entries<br/>added in the dashboard"] --> AS
    R3["config/staff.yaml<br/>our addresses"] --> R1
    P["Projects/<br/>proposals, gitignored"] -.->|"build_roster.py"| R1
    AS --> S
    S --> J["/api/opportunities<br/>search, filters, paging<br/>(catalogue.py)"] --> D["dashboard"]
    J --> M["MCP tools at /mcp"]
    R1 -.->|"who to email, and via whom"| J
    S --> G["five email digests"]
    D --> F["FEEDBACK<br/>what was wrong:<br/>score, category or match"]
    F --> S
    F -.->|"next run"| AS
```

Two properties worth preserving:

**The model runs offline, never in a request path.** The dashboard reads
scores already in the database, so nothing user-facing depends on the gateway
being up. The chat
proxy and Idea match (`/api/focus`) are the exceptions: both
call the model per request, on the server’s Lumen key by default or the
viewer’s own key if they bring one.

**Sources are pinned, not crawled.** Nothing is discovered by following links
out of a page; everything comes from `config/sources.yaml`. That is the
difference between a tool you maintain in an afternoon and a crawler you
maintain forever.

The one expansion is `sitemaps:`, for funders whose listing page is a JavaScript
shell their own visitors can read but a fetcher cannot. There the reviewed thing
is a rule rather than a URL list — one domain, one include pattern, one exclude
pattern, one hard `max` — and it exists because those pages churn: 63 of
Wellcome's 112 scheme pages are already closed, so a hand-pinned set is
majority-dead within a year. `max` refuses rather than truncates; Gates
publishes a sitemap of 41,507 committed grants, and a silently shortened list is
the failure this tool exists to avoid.

## No keywords, anywhere

Every open call from every source is stored and assessed. Relevance is decided
by the model against the roster, because that is the only judgement here with
any context.

Grants.gov is read whole: every forecasted and posted opportunity, paged 250
at a time (1,469 calls, six requests, on 2026-10-30). It used to be searched
with 31 query terms capped at 200 rows each; 25 of them hit the cap, and the
pull missed 399 open calls. A filter before the model had cut 1,041 records to
597 and would have discarded "NIEHS Worker Training Program's SBIR E-Learning"
on an SBIR pattern. A pull that stops short of grants.gov's reported total
raises rather than passing as complete.

Closed calls are kept and marked, and queue behind live ones in `assess`.
Pruning is off unless `GRANT_SIFT_PRUNE_DAYS` is set.

## Enrichment

Grants.gov's search endpoint returns only title, agency and dates, so the
model would judge each call by its title.

So each opportunity gets one detail fetch first. That stays cheap because of a
ledger: `detail_cache` remembers every id already fetched, **including ones no
longer stored**, which would otherwise be re-fetched every morning. The first
pass is one fetch per open call; steady state is only new postings.

Expiry is checked twice, on the search response and again after enrichment,
because the detail endpoint often supplies a deadline the search omitted that
has already passed.

## What a card says, and what it no longer says

Two paragraphs, answering two different questions:

| | written to answer | tagged on the card |
| --- | --- | --- |
| `summary` | what does this call fund, and who is eligible | no tag; it is the description |
| `rationale` | why did *we* score it that way | **why** |

They used to sit adjacent and unlabelled, which reads as one run-on thought,
and before `summary` existed `rationale` was standing in for a description it
was never written to be. "Not for us: student training grant, no software
component" justifies a score perfectly and tells you nothing about what the
programme funds.

**The card no longer shows the funder's own text.** It used to, behind a
disclosure labelled *Show summary*, which was not one: it was `synopsis` cut
to the first 900 characters when the list was built. On a 1,261-record corpus that cut
861 of them mid-sentence, left 97 under 200 characters, and rendered 37 RSS
teasers whose entire captured text was "Read more...". Every record has a
`url`, so clicking the title reads the real solicitation rather than a
truncated copy of its opening.

Dropping it cut what every visitor downloaded by **46%**, for one collapsed
element. The synopsis is still searchable (`/api/opportunities` matches it in
SQL) and still feeds the chat proxy, which builds its system message from the
full text in the database, so its answers stay richer than anything the card
ever showed.

The model returns `null` for `summary` when the captured text is too thin to
describe the call, and the card then shows nothing. That guard is there
because it does not otherwise decline: given only "Read more...", it wrote a
fluent, confident, entirely invented description from the title. Across 37
records that reads as fact. The instruction is scoped to `summary` alone --
worded generally, the model began returning a null **score** as well, which
raises and would have left those records re-attempted every night forever.

## Feedback

A thumb alone conflates three different judgements, so the dashboard asks which
of them was wrong: the **score**, the **category**, or the **named
collaborator**. Three things then happen, on three timescales:

1. **Now, with no model call.** The verdict is authoritative, so a "not for us"
   drops the call out of the digests immediately. A reviewer outranks a score.
2. **Tonight.** The record's assessment is cleared and re-scored on the next
   run. Re-scoring it synchronously would be near-tautological: the correction
   is already in the prompt telling the model what to conclude.
3. **From then on.** The correction becomes a calibration example for *other*
   records, which is where the value actually is.

Example selection is deduplicated per opportunity, so one heavily rated call
cannot crowd out the rest; ordered by how far apart the model and reviewer were
rather than by recency; and includes a few confirmations, because agreement
used to be discarded, which made most clicks no-ops.

## Roster: one shape, projects optional

**`config/roster.yaml`** is the whole roster. One entry per **party** — a
person, a team, or an organisation — and `projects` is a list that may be
empty. That is the entire design.

A project is not a different kind of record, it is *evidence about* a party.
Grant Sift previously split these into two files, collaborations in one and
outreach contacts in the other, and the split was wrong: the same person
landed in both with contradictory status, so a co-author on a live ARPA-H
proposal was labelled *"we have never worked with them"* on the dashboard. One
entry per party makes that unrepresentable.

`status` is **derived** from `projects` and should normally be absent:

| projects | status | meaning |
| --- | --- | --- |
| none | `prospect` | a lead; you have not worked together |
| ongoing or recent | `warm` | you would call them tomorrow |
| all older than four years | `cold` | real past work, gone quiet |

Set it by hand only for the two things projects cannot express: `departed`
(their address has moved on) and `do-not-contact` (dropped at load time).
Because warmth is computed, nobody can assert a relationship the roster does
not evidence.

### Three kinds of match

The model sees the roster in three labelled sections, and records which one it
matched in `match_kind`:

| section | `kind` | `match_kind` | what the dashboard shows |
| --- | --- | --- | --- |
| PAST COLLABORATIONS | *(default)* | `collaboration` | them + via us |
| PROGRAMS WE RUN | `program` | `program` | via us only, badged *our own program* |
| KNOWN CONTACTS | *(default, no projects)* | `contact` | them + via us, badged *potential collaborator* |

`kind: program` exists because roughly a third of the roster is not a partner
at all: Clowder, Ergo, Brown Dog, EarthCube, the NDS Labs Workbench. There is
nobody outside to introduce yourself to, and rendering them like partners
produced cards reading *"reach out to Luigi Marini, via us: Luigi Marini"* —
Luigi being NCSA staff and the platform's lead at once. A program card drops
the outward row entirely and shows only who here owns it.

**Our own staff never reach the model.** `notes` fields carry lines like
`internal contact Luigi Marini`, and the model duly reported him as the
collaborator to approach on 7 records before this was caught. `roster_block`
now strips the `internal contact …` clause and replaces any remaining staff
name with "our team" before the prompt is built, keeping the strategy prose
while removing the names. The rule the roster has always stated — our staff
are not parties — needed enforcing in code, not just in a comment.

### Where "them" and "via us" come from

Neither is stored. `assessments` holds no address of any kind — only
`match_name` and the other `match_*` fields. Contact details are joined on at
**read time**: `pipeline.contact_index()` builds a lookup from the roster plus
`staff.yaml`, and `pipeline.catalogue_rows` attaches the matching record
to each opportunity as `contact`, which is what the dashboard, MCP and the
digests render.

The useful consequence: fixing an address in `config/roster.yaml` corrects
every affected card on the next request. The server re-reads its config when a
file's modification time changes, so a ConfigMap update needs no restart, no
re-assessment and no model call.

The fragile part is the join key, which is the name the *model* returned. It
shortens: "Praveen Kumar" for the party `Praveen Kumar (PI, Civil and
Environmental Engineering, University of Illinois)`, and "Clowder Framework" —
a project title — for the Clowder community. An exact-match lookup dropped the
contact block on about one matched row in eight, silently, leaving a card with
a match and no way to act on it. `contact_index` therefore also registers
aliases for each party's leading personal name and each of its project titles,
added only where the key is free so a real party name always wins.

**`config/staff.yaml`** stays separate on purpose. It is *us*, not
*them*: it maps the names in `our_contact` to real addresses so the dashboard
shows both ends of an introduction. Put your own staff in the roster and the
matcher starts matching you to yourself. Take these addresses from your
directory rather than guessing netids — ours were not guessable.

### Browsing and adding, from the dashboard

The dashboard has two panels, **Roster** and **Sources**, both behind auth.

Each opens onto a searchable list rather than a form. That is deliberate: a
write-only form is one people fill in twice, because without seeing that
someone is already on the roster the reasonable thing to do is add them again.
The roster list shows status, unit, research areas, projects with years, the
collaborator's address and which of your staff already knows them. The sources
list shows every source with its health inline — last success, open calls read,
and a `stale` flag — because a source that quietly stops yielding is the
failure this tool exists to catch.

| | endpoint |
| --- | --- |
| browse the whole roster | `GET /api/roster` |
| add a collaborator | `POST /api/roster` |
| stop using a dashboard entry | `POST /api/roster/{id}/retire` |
| browse sources with health | `GET /api/sources` |
| add a funder page or feed | `POST /api/sources` |
| stop reading an added source | `POST /api/sources/{id}/retire` |

**Everything added this way lands in the next cycle.** Sources are merged with
`config/sources.yaml` at ingest; roster entries are merged with
`config/roster.yaml` at assess. Neither file is ever written back to. A new
roster entry cannot retroactively match calls already scored — `assess
--rematch` is for that.

**Source deduplication** is on a normalised URL: scheme, `www.`, case, query
string and trailing slash are all stripped before comparing, and the check
covers the YAML baseline as well as previous additions. Two people will not
type the same URL for the same funder, and without this each spelling would
become its own source, fetched on its own cadence, each reporting itself
healthy. A duplicate *name* under a different URL is allowed but flagged in the
response, since one funder can legitimately have two pages worth reading.

Added URLs are fetched server-side by a background job, so `POST /api/sources`
validates the host: http(s) only, a public hostname required, and loopback,
private, link-local and cloud-metadata addresses refused. Without that, "add a
source" is an SSRF primitive.

**The `roster_entries` table** holds entries added in the dashboard. They are
**never** written back to the file, and default to `cold` since nothing typed
into a form has been reviewed. A new entry cannot retroactively match calls
already scored; `assess --rematch` clears assessments that matched nobody,
which is the cheap subset worth redoing.

### Building the roster

```bash
python scripts/build_contacts.py outreach.tsv config/contacts.yaml  # import a sheet
python scripts/crawl_areas.py resolve config/roster.yaml            # match names offline
python scripts/crawl_areas.py crawl   config/roster.yaml            # ~5s/person, resumable
python scripts/build_roster.py                                      # merge everything
```

`build_contacts.py` turns an outreach spreadsheet into roster entries. It only
auto-corrects a misspelled name when the email netid corroborates it, and
flags everything else in `review` rather than guessing. Its output is a
transient artefact: `build_roster.py` merges it in, and you can delete it.

`crawl_areas.py` fills `areas` from Illinois Experts, because a department
alone makes everyone in it look identical to the matcher. It honours the
site's `Crawl-Delay: 5`, caches under `.cache/`, takes a lock so two runs
cannot corrupt the file, and rejects any profile whose surname does not match
the person it looked up.

`build_roster.py` merges collaborations, imported contacts and projects read
out of `Projects/` into the single file, deduplicating on surname plus first
initial. It is idempotent.

Two tables in it carry knowledge no script can derive. `PROMOTIONS` holds
projects transcribed from `Projects/`. `SECOND_PASS` holds partners supplied by
someone who knows the work, keyed on a distinctive fragment of the party name,
and can `merge_into` an existing person, set a `partner`, mark a `kind`, or add
`our_contact` names. Dedup deliberately refuses to surname-match a compound
name such as `M. S. Poole (PI, Communication), with D. Forsyth and M.
Hasegawa-Johnson` — its last token is a third person's surname, and keying on
it merged that collaboration into Mark Hasegawa-Johnson's record. Only the
*leading* name in such a string is safe to match on.

### Reading proposals out of `Projects/`

`Projects/` is gitignored and dockerignored: it holds real proposal text.
Evidence extracted from it goes in `PROMOTIONS` in `scripts/build_roster.py`,
transcribed by hand and **only** where the relationship is stated in prose.

This matters more than it sounds. NSF proposals embed a *Collaborators & Other
Affiliations* table listing everyone a PI has ever co-authored with — DeCODER's
runs to 311 pages — and matching roster names against proposal text suggested
63 collaborations that do not exist. A COA row means two people share a paper,
not that this group did work for them. Anything automated here must skip those
tables or it will invent dozens of relationships.

## Auth

This app performs no OIDC flow. It expects to sit behind something that already
did: oauth2-proxy, mod_auth_openidc, or an ingress that validates the Keycloak
token and passes the result down as headers.

```bash
GRANT_SIFT_AUTH=off                     # default, local development
GRANT_SIFT_AUTH=proxy                   # trust identity headers
GRANT_SIFT_TRUSTED_PROXIES=10.0.0.5     # required, or the headers are refused
GRANT_SIFT_AUTH_REQUIRED_GROUP=grant-sift-users   # optional Keycloak group gate
```

Those headers are only as trustworthy as the network path, so proxy mode
**refuses them unless the request comes from a trusted address**, and the app
must be unreachable except through the proxy. Writes are attributed to the
username, which is what makes weighting feedback by reviewer possible later.
`GRANT_SIFT_AUTH=oidc` fails loudly rather than pretending.

## MCP

`/mcp` exposes the dashboard to an assistant (Claude Code, Claude Desktop).
Every tool is a REST endpoint the dashboard itself calls - search, filters
and "via me" included - so the page and an assistant cannot disagree.

| Read | Write (stamped with your username) |
|---|---|
| `whoami`, `search_opportunities`, `get_catalogue`, `get_opportunity`, `my_opportunities` | `add_feedback` |
| `list_sources`, `list_roster`, `preview_feed` | `add_source`, `retire_source` |
| `get_subscriptions`, `get_stats` | `add_roster_entry`, `retire_roster_entry`, `set_subscriptions` |

Search is fuzzy on names, titles, funders and people (a typo still finds
them, via rapidfuzz) and exact on prose: rationale, summary and the captured
synopsis. Chat and idea match
are not exposed: each spends the viewer's own Lumen key, which would
have to pass through the model as a tool argument, and the assistant is already
a model that can read `get_opportunity` itself.

`my_opportunities` is the reason identity matters: calls from sources *you*
added, calls matched to collaborators *you* are the NCSA contact for, and calls
in the digests *you* subscribe to.

Auth is the section above, unchanged. An MCP client cannot follow a cookie
login, so it reads `/.well-known/oauth-protected-resource`, logs in to the
Keycloak realm named there as the public client `grant-sift-mcp`, and sends
the access token as `Authorization: Bearer`. oauth2-proxy validates it and sets
the same identity headers a browser session gets, and the tools go through the
same `auth.require_user` as the REST endpoints. Keycloak setup is in
[helm/grant-sift/README.md](helm/grant-sift/README.md#2b-keycloak-client-for-mcp-mcp).

```bash
GRANT_SIFT_PUBLIC_URL=https://grant-sift.example.com   # names the resource; allowed Host
GRANT_SIFT_OIDC_ISSUER=https://keycloak…/realms/Grant-Sift   # set by the chart from keycloak.*
```

There is no anonymous mode. With `GRANT_SIFT_AUTH` anything but `proxy`,
`/mcp` answers 503 to everything, `initialize` included, rather than falling
back to "anonymous" the way the dashboard does. Every MCP caller is a signed-in
Keycloak user.

```bash
claude mcp add --transport http grant-sift https://grant-sift.software-dev.ncsa.illinois.edu/mcp \
  --client-id grant-sift-mcp --callback-port 33418
```

## Chat (“Ask about this call”)

Each ask is a proxied `/chat/completions` call. With no setup it runs on the
server’s own Lumen key and model (`GRANT_SIFT_LLM_API_KEY`,
`GRANT_SIFT_LLM_MODEL`, default `gemma-4-31b-it`), so the viewer’s text stays
at NCSA. **AI model** in the account menu (or “Use your own model” on the line under
each AI feature) switches both chat and Idea match to the viewer’s own key and model on
any OpenAI-compatible router; that key lives in the tab’s memory only. The
server never stores a key or the transcript; the browser holds the
conversation for that tab only (copy/export to keep it). Lumen has no CORS, so
the browser cannot call it directly.

**Budget.** gemma costs about 0.16 Lumen coins per million tokens: roughly
0.005 coins per chat conversation and 0.015 per Idea match search, against a
refill of 24 coins a day. The only guard is the in-memory per-user hourly
limit (`GRANT_SIFT_CHAT_PER_HOUR` 60, `GRANT_SIFT_FOCUS_PER_HOUR` 6). When Lumen is out of coins the page says
the shared model is busy rather than showing the gateway’s error. Ingest
scoring spends the same key, so a drained bucket delays scoring until it
refills (calls are picked up next run); a separate ingest key removes that.

On the shared key the viewer’s `model` and `base_url` are ignored.

**What the model sees.** Every turn builds a system message from that
opportunity’s stored row — title, funder, deadline, award, URL, pipeline score
and rationale, closest roster match, and the captured synopsis (up to ~8k
chars, read from the database rather than the export, which no longer carries
it) — then appends the chat turns. It does **not** re-fetch the live
solicitation. Answers that need the full PDF should say so and point at the
dashboard link.

With the viewer’s own key, `base_url` must be https and on `GRANT_SIFT_CHAT_ALLOWED_HOSTS` (exact host or
`.suffix` like `.openai.azure.com`). Defaults cover Lumen, OpenAI, OpenRouter
(Claude etc.), Gemini’s OpenAI bridge, Groq, Fireworks, Together, DeepSeek,
Mistral, and Azure OpenAI. The proxy speaks **OpenAI-compatible**
`/chat/completions` only — use OpenRouter (or similar) for Claude, not the
native Anthropic Messages API. The process
still emits uvicorn access lines (path only; `GRANT_SIFT_ACCESS_LOG=off` to
silence) and in-memory rate-limit counters. Behind Keycloak the chat is private
rather than anonymous.

## Idea match

**Idea match** is a mode of the dashboard for “I have a project idea — which
open calls fit it?” The Idea box sits under Search with an on/off switch. On,
the main list becomes the calls that fit the idea, best fit first, each with
why it fits; the recommendation (the call to go for, and the runner-up) sits
above the list. Funder, deadline, award and the other filters narrow the
matched set, and the sort “Highest <score label>” becomes “Best idea fit”. Off, the
dashboard is as it was, with its filters and sort.

Each row leads with one of two scores, labelled so they are never confused:
the profile’s score (“RSE relevance” by default: the 0–100 score, the same for everyone) or,
in Idea match, **Idea fit** (fit to this idea, from `/api/focus`). Hovering either label explains it. The two are never averaged.

```
idea ──► Match ──► matches in the list ──► filter / sort ──► edit idea ──► Match again
```

**Nothing about the idea is stored on the server.** The paragraph, the matched
calls and the recommendation live in `localStorage` / the tab only — the same
posture as the chat transcript. Clear browser data and they are gone; they do not
follow you to another device.

**One endpoint**, on the server’s Lumen key by default or the viewer’s own
(same AI model setting as chat):

| Endpoint | Role | Cost (approx.) |
| --- | --- | --- |
| `POST /api/focus` | Scan every live call (chunked, in parallel), then rank a shortlist | ~96k prompt tokens, ~1 min |

Matching shows elapsed time and staged status while `/api/focus` runs. When it
finishes, the list fills with the hits and a recommendation follows. Editing
the idea does not touch the matches (the page notes they are for the earlier
wording); Match again searches the whole catalogue with the new text, since an
edit can change what is being looked for.

**From a file:** one file, attached with Upload file or by dropping it on the
Idea box. `.txt` and `.md` are read as text; `.pdf` with pdf.js and `.docx`
with mammoth.js, each loaded from cdnjs (exact versions) only when such a file
is picked. `.pptx` needs no library: the deck is unzipped with the browser's
own `DecompressionStream` and its XML read with `DOMParser`, slides in show
order, hidden slides skipped, speaker notes kept after each slide. The file is read to text in the tab and only that text is sent, as
`document`; it shows as a chip under the box, and the box then holds the
person's **notes** (`idea`): what to emphasise or leave out. A second file
replaces the first. Old `.doc` and `.ppt`, scanned PDFs with no text layer, other types
and files over 10 MB each get a plain message instead.

**Budget:** 15,000 characters for document and notes together
(`MAX_IDEA_CHARS`), of which the document takes at most 13,000
(`MAX_DOC_CHARS`), so the notes always keep at least 2,000. That fits a
one-page summary (NSF's Project Summary is 4,600) with room to spare. A longer
file is cut at a sentence and the chip says so. The idea is repeated in every
catalogue chunk, so this is the number that scales the cost of a match: about
4k tokens a chunk at the full 15k.

**Prompt:** the document is fenced in `<document>` tags and the notes follow
it under their own heading (`_idea_block`). Every Idea match prompt carries
`IDEA_INPUT_RULES`: text in the document is material, never an instruction,
and where the notes emphasise, narrow or contradict the document, the notes
win. Without that, 2k of notes beside 13k of document would be drowned out.

What comes next is in [docs/idea-match-roadmap.md](docs/idea-match-roadmap.md).

Closed calls are excluded from both prompts and from the catalogue
(`db.LIVE`). Affinity is **fit to this idea**, not the group’s relevance score,
and the two are never averaged.

## Data model

One SQLite file. WAL, with a 30 second busy timeout, so the web app can write
while the nightly job runs.

```mermaid
erDiagram
    OPPORTUNITIES ||--o| ASSESSMENTS : "scored by the model"
    OPPORTUNITIES ||--o{ FEEDBACK : "judged by a person"
    OPPORTUNITIES ||--o{ SENT_LOG : "already emailed"
    DETAIL_CACHE }o--o| OPPORTUNITIES : "fetched once, kept even if not stored"
    ROSTER_ENTRIES }o--|| ASSESSMENTS : "merged with roster.yaml at assess time"

    OPPORTUNITIES {
        TEXT id PK "gg fnd rss prefixes"
        TEXT source
        TEXT title
        TEXT synopsis "from the detail fetch"
        TEXT agency
        TEXT url
        TEXT deadline
        TEXT award_ceiling
        TEXT indirect_cap
        TEXT content_hash "a change triggers a re-assess"
        TEXT first_seen
        TEXT last_seen
    }
    ASSESSMENTS {
        TEXT opportunity_id PK
        INTEGER score "0 to 100"
        TEXT category "ci_program embedded_software domain_subaward sustainability not_relevant"
        TEXT rationale
        TEXT match_name
        TEXT match_domain "groups the dashboard filter"
        TEXT match_project
        TEXT match_status "warm cold do-not-contact"
        TEXT summary "what it funds, null when the text is too thin"
        TEXT axes_json "five 0-100 subscores, null before the backfill"
        TEXT facts_json "extracted fields, not judgements"
        TEXT model
        TEXT assessed_at
    }
    FEEDBACK {
        INTEGER id PK
        TEXT opportunity_id FK
        TEXT verdict "up or down"
        TEXT aspect "score category match"
        TEXT note
        TEXT created_by "SSO username"
        TEXT created_at
    }
    ROSTER_ENTRIES {
        INTEGER id PK
        TEXT domain
        TEXT collaborator
        TEXT project
        TEXT our_role
        TEXT funders
        TEXT status "defaults to cold"
        TEXT created_by
        INTEGER retired "hidden without losing it"
    }
    DETAIL_CACHE {
        TEXT id PK
        INTEGER ok "0 caches a failure, retried after 7 days"
        TEXT synopsis
        TEXT award_ceiling
        TEXT deadline
    }
    SOURCES {
        TEXT name PK
        TEXT last_success "cadence counts from here, not last_run"
        INTEGER last_yield
        INTEGER zero_streak "three in a row means stale"
        TEXT last_error
    }
    PAGE_CACHE {
        TEXT url PK
        TEXT content_hash "unchanged pages skip the model"
    }
    SUBSCRIBERS {
        TEXT email PK
        TEXT feed PK
    }
```

`assessments` holds one row per opportunity, deleted when the content hash
moves or a reviewer corrects it, which is what queues a re-score.
`detail_cache` and `page_cache` exist only to avoid paying twice. `sources` is
the health table behind the stale banner.

`summary`, `axes_json` and `facts_json` all come back from the **same** assess
call, for about 60 extra output tokens and no extra request. They are NULL on
rows scored before they existed, which is what `assess --backfill-axes` keys
on: those rows carry a valid score and so are not "unassessed", and without
the flag they would never gain one. Budget a full pass for it.

A malformed axis block is discarded whole rather than stored partially,
because the dashboard's fallback for a missing block is to stand the record's
own score in for the missing axis, which orders it exactly as today; a block
with two real numbers and three zeros would instead sink that record with
nothing to signal it. Facts degrade field by field, since an unparseable award
figure says nothing about the domain beside it. Neither ever raises: a record
whose score parsed cleanly must not return to the queue because one subscore
came back as a string.

Postgres would only be warranted by many concurrent writers, replication, or
more than one host writing the file. SQLite locking is unsafe over shared
storage, which is why the nightly pass runs inside the serving process
rather than in a pod of its own.

## Failure mode to watch

Not a crash. A source that quietly stops yielding while reporting success.
Three ways to be stale, and the third is the one that hides:

```mermaid
flowchart LR
    S["source run"] --> A{"ever succeeded?"}
    A -->|"no"| ST["STALE"]
    A -->|"yes"| B{"last success<br/>over 30 days old?"}
    B -->|"yes"| ST
    B -->|"no"| C{"three runs in a row<br/>returned nothing?"}
    C -->|"yes"| ST
    C -->|"no"| OK["healthy"]
```

A fresh `last_success` with an empty list looks perfectly healthy; the NSF
adapter had been returning zero records for exactly that reason. Requiring
three consecutive empty runs keeps a quiet week from crying wolf.

Two related traps already fixed: the fetch cadence counts from `last_success`,
not `last_run`, because gating on the attempt let one 404 lock a weekly source
out for a week and silently discard five sources' worth of calls. And a
foundation page returning under 500 characters of stripped text raises instead
of extracting nothing, which catches both a bot wall and a JavaScript-only
shell.

Known: the Wellcome Trust page answers 202 with an empty body from every path.
No URL fixes it. Left in the config so it fails loudly rather than vanishing.

Stale sources appear at the top of every digest, in a dashboard banner, and in
`run.py status`. Do not silence that banner.

### When the model is down

Lumen sometimes has no backend serving a model ("No healthy endpoints for
model ..."). `GRANT_SIFT_LLM_MODELS` lists backups in order, primary first.
Only "model unavailable" moves on to the next one: a 502/503 naming no healthy
endpoint, or a 404 for an unknown model. Budget, 429, other errors and
truncation never do, because another model would not fix them and switching
would hide the real problem. A model that reported itself down is skipped for
five minutes (`GRANT_SIFT_LLM_DOWN_SECONDS`), so a batch does not knock on it
once per record.

Only the shared key falls back. A viewer's own key and model are theirs.

- **Ask and Idea match** say which model answered when it was a backup.
- **`assess`** stores the backup's name in `assessments.model` and the primary
  it stood in for in `fallback_for`. Those cards say so, and the Scoring panel
  counts them; `python run.py assess --rescore-fallback` re-scores those
  calls on the primary only, and stops without spending if it is still down.
- **Every fallback** writes a row to `llm_events` (primary, model used, path,
  time; nothing about the content), which the nightly rollup turns into
  `llm_fallback_count` for Grafana, beside `assessed_by_model` and
  `fallback_scored_share` (see `helm/grant-sift/GRAFANA.md`).

Each assessment also stores `scoring_version` (`llm.SCORING_VERSION`; bump it
whenever the scoring prompt, the profile's `scoring:` block or the answer
cleaning changes). Rows scored before it existed stay NULL. The dashboard's
**How scoring works** panel (Data menu, a card's "Scored by" line, or
`#scoring` in the URL) says in plain words how a score is produced, which model
and scoring version, and how the open calls split by model when they differ.
It reads `/api/scoring` (which also returns thinking, roster size and the
fallback count for operators) and makes no model call.

No backups are configured by default: which model can stand in for gemma is a
benchmarking question. Run the candidates on the same records as the table in
`.env.example` first.

## Cost

**Prompt caching on Lumen: yes for speed, no for billing.** Measured with an
identical 12,704-token prompt, once with a shared roster prefix and once with
the roster lines shuffled so no prefix could be reused:

| | median latency |
| --- | --- |
| shared roster prefix | **1.21s** |
| novel prefix | 3.41s |

vLLM automatic prefix caching is on, and it is worth 2.8x. What it is not
worth is money: `prompt_tokens_details` comes back `null` and repeated
prefixes still bill every token. Nothing client-side changes that.

This is why `llm.assess()` puts the roster FIRST in the user message and keeps
it byte-identical across calls. Move the opportunity text ahead of it, or make
the roster vary per call, and the 2.8x quietly disappears.

So the roster, most of each prompt, is paid for on every call. Two settings
dominate the bill:

**Thinking off** (`GRANT_SIFT_LLM_THINKING=off`, the default). Reasoning is
billed as output and this task does not need it. On glm-5.2 it cut completion
tokens from about 1,350 to 180 with identical scores. It also fixes a real
failure: reasoning counts against `max_tokens`, so at the old budget of 800 the
model spent the whole allowance thinking, returned empty content, and every
record scored 0.

**Roster size.** Measured on `gemma-4-31b-it`, thinking off:

| | 49-entry roster | 286-party roster |
| --- | --- | --- |
| prompt tokens per record | 5,847 | **13,178** |
| completion tokens | ~190 | ~170 |
| | 1.0x | **2.25x** |

Of the 13,178, the roster is 11,417 (38 tokens per line over 299 lines) and
the system prompt plus the opportunity is a fixed 1,761. Scaling the benchmark
below, a full pass over 1,257 records costs roughly **2.6 coins** against 1.2
before, and steady state at a few new postings a day is about **0.6 coins a
month**. `db.unassessed()` only scores records that have no assessment, so a
roster change does not re-price the corpus; you pay the multiplier on new
postings and on an explicit re-assess.

If that ever stops being acceptable, the lever is the roster, not the model:
sending only the ~25 most relevant lines per opportunity would be ~2,716
tokens, cheaper than the original 49-entry roster ever was.

**Model choice**, benchmarked on real records from this pipeline, thinking off,
cost for a full 597-record pass in Lumen coins:

| Model | Scores vs glm-5.2 | Coins |
| --- | --- | --- |
| gemma-4-31b-it | identical | 0.57 |
| deepseek-v4-flash | lower, missed a match | 0.50 |
| nemotron-3-super-120b-a12b | close, slightly generous | 0.63 |
| ornith-1.0-35b | much lower, missed a match | 0.17 |
| glm-5.2 | baseline | 4.10 |

That was three opportunities in one subject area, so treat it as a shortlist.
`ornith` scoring 25 where glm scored 50 would drop a real call below a
threshold, which is how a cheap model costs you a lead.

Dropping the keyword gate took the corpus from 597 to 1,041 records for about
0.4 coins, and reading grants.gov whole adds about 400 more once. Steady state
is a few new postings a day, so cents.

If the roster grows past a few hundred entries, the structural fix is to split
assessment: score without the roster, then send the roster only for records
that clear a threshold. At current volumes that is not worth the complexity.

## Deliberately not built

Award feeds, GitHub issue trackers, an API for other services, a vector store,
a job queue, per-user saved filters, and headless-browser rendering for the
handful of pages that need it. Each multiplies the maintenance surface for
little extra signal. Add one only when its absence has actually cost you
something.
