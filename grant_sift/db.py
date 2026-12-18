"""SQLite store. One file holds every bit of state the pipeline has."""

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import profile

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    name          TEXT PRIMARY KEY,
    kind          TEXT,              -- api | page | feed
    url           TEXT,
    last_run      TEXT,
    last_success  TEXT,
    last_yield    INTEGER DEFAULT 0,
    zero_streak   INTEGER DEFAULT 0,  -- consecutive successful runs that yielded nothing
    last_error    TEXT
);

CREATE TABLE IF NOT EXISTS page_cache (
    url           TEXT PRIMARY KEY,
    content_hash  TEXT,
    fetched_at    TEXT
);

CREATE TABLE IF NOT EXISTS detail_cache (
    id            TEXT PRIMARY KEY,   -- opportunity id, e.g. gg:356129
    ok            INTEGER DEFAULT 1,  -- 0 when the fetch failed
    synopsis      TEXT,
    award_ceiling TEXT,
    deadline      TEXT,
    fetched_at    TEXT
);

CREATE TABLE IF NOT EXISTS opportunities (
    id             TEXT PRIMARY KEY,
    source         TEXT NOT NULL,
    external_id    TEXT,
    kind           TEXT DEFAULT 'solicitation',
    title          TEXT NOT NULL,
    synopsis       TEXT,
    agency         TEXT,
    url            TEXT,
    deadline       TEXT,             -- ISO date, or NULL if rolling/unknown
    award_ceiling  TEXT,
    indirect_cap   TEXT,             -- surfaced in the digest; changes whether it is worth taking
    content_hash   TEXT,
    first_seen     TEXT,
    last_seen      TEXT,
    raw            TEXT
);

CREATE INDEX IF NOT EXISTS idx_opp_deadline ON opportunities(deadline);
CREATE INDEX IF NOT EXISTS idx_opp_source   ON opportunities(source);

-- Identifiers that name one call wherever it is listed (see call_keys()).
CREATE TABLE IF NOT EXISTS call_keys (
    opportunity_id  TEXT NOT NULL,
    key             TEXT NOT NULL,   -- num:RFAOD24011 | gg:355439 | url:host/path
    PRIMARY KEY (opportunity_id, key)
);
CREATE INDEX IF NOT EXISTS idx_call_keys_key ON call_keys(key);

CREATE TABLE IF NOT EXISTS assessments (
    opportunity_id   TEXT PRIMARY KEY,
    score            INTEGER,
    category         TEXT,
    rationale        TEXT,
    match_name       TEXT,
    match_kind       TEXT,            -- collaboration | contact
    match_domain     TEXT,
    match_project    TEXT,
    match_status     TEXT,
    match_rationale  TEXT,
    summary          TEXT,            -- what it funds and who is eligible
    axes_json        TEXT,            -- five 0-100 subscores, NULL before #8
    facts_json       TEXT,            -- extracted fields, not judgements
    model            TEXT,
    input_hash       TEXT,
    assessed_at      TEXT,
    requeued         INTEGER DEFAULT 0, -- feedback asked for a re-score; old score shown until then
    fallback_for     TEXT,            -- the primary model a backup stood in for (#67), else NULL
    scoring_version  INTEGER,         -- llm.SCORING_VERSION when scored; NULL before #66
    FOREIGN KEY (opportunity_id) REFERENCES opportunities(id)
);

CREATE TABLE IF NOT EXISTS feedback (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id  TEXT,
    verdict         TEXT,            -- up | down
    aspect          TEXT,            -- score | category | match: what was wrong
    note            TEXT,
    created_by      TEXT,            -- SSO username when auth is on
    created_at      TEXT
);

CREATE TABLE IF NOT EXISTS roster_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    domain       TEXT NOT NULL,
    collaborator TEXT NOT NULL,
    project      TEXT,
    years        TEXT,
    our_role     TEXT,
    funders      TEXT,               -- comma separated, kept as written
    status       TEXT DEFAULT 'cold',
    notes        TEXT,
    created_by   TEXT,
    created_at   TEXT,
    retired      INTEGER DEFAULT 0   -- hidden from the merge without losing it
);

CREATE TABLE IF NOT EXISTS source_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    url          TEXT NOT NULL,
    kind         TEXT DEFAULT 'page',   -- page | feed
    cadence      TEXT DEFAULT 'weekly',
    notes        TEXT,
    dedup_key    TEXT UNIQUE,           -- normalised URL; the uniqueness guarantee
    created_by   TEXT,
    created_at   TEXT,
    retired      INTEGER DEFAULT 0      -- hidden from ingest without losing it
);

-- Our own people, added through the dashboard. The other half of
-- config/staff.yaml, merged with it by pipeline.load_staff. Never roster
-- parties: see load_staff.
CREATE TABLE IF NOT EXISTS staff_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    as_written   TEXT NOT NULL,         -- join key for our_contact; the name, from the dashboard
    name         TEXT NOT NULL,
    email        TEXT NOT NULL UNIQUE,  -- lowercased; the uniqueness guarantee
    title        TEXT,
    office       TEXT,
    note         TEXT,
    created_by   TEXT,
    created_at   TEXT,
    retired      INTEGER DEFAULT 0      -- hidden from the merge without losing it
);

CREATE TABLE IF NOT EXISTS subscribers (
    email       TEXT,
    feed        TEXT,
    created_at  TEXT,
    PRIMARY KEY (email, feed)
);

CREATE TABLE IF NOT EXISTS sent_log (
    feed            TEXT,
    opportunity_id  TEXT,
    sent_at         TEXT,
    PRIMARY KEY (feed, opportunity_id)
);

-- Nightly snapshots for Grafana (/api/stats). Written by the same in-app
-- daily job as ingest/assess — not a separate CronJob.
CREATE TABLE IF NOT EXISTS telemetry_daily (
    day          TEXT NOT NULL,   -- YYYY-MM-DD (GRANT_SIFT_DAILY_TZ)
    metric       TEXT NOT NULL,
    dim          TEXT NOT NULL DEFAULT '',  -- source | category | aspect | feed | band
    value        REAL NOT NULL,
    recorded_at  TEXT NOT NULL,
    PRIMARY KEY (day, metric, dim)
);
CREATE INDEX IF NOT EXISTS idx_telemetry_metric_day ON telemetry_daily(metric, day);

-- One row each time the shared key fell back to a backup model (#67): per
-- record in assess, per request in Idea match and Ask. Without it an outage
-- during a request leaves no trace. Nothing about the request goes in.
CREATE TABLE IF NOT EXISTS llm_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL DEFAULT 'fallback',
    primary_model TEXT NOT NULL,
    used_model  TEXT NOT NULL,
    path        TEXT NOT NULL,     -- assess | idea | ask | extract
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_events_created ON llm_events(created_at);
"""


# A closed call stays in the database -- the record of what was once open is
# the point, and prune_expired is still opt-in -- but it is no longer offered
# to anything downstream. Nor is a second copy of a call already shown under
# another source (duplicate_of, see link_duplicates): scoring it twice spends
# twice, and listing it twice is the noise this filter exists to remove. Expired rows are excluded from the catalogue and
# from every prompt built for the model: a call nobody can apply to cannot be
# the right answer to "what should I write for", and paying to score or to
# rank one spends the budget and the context window on a dead record.
#
# Rolling calls (deadline IS NULL) are live by definition and always kept, the
# same carve-out prune_expired makes. Applied in SQL rather than filtered in
# Python so the LIMIT in unassessed() counts only rows that will be scored.
#
# Written against the alias `o` for opportunities, which every query using it
# already uses. date('now') is UTC, matching adapters.is_expired; no grace day
# here, because that grace exists to keep a just-closed record out of the
# database, and these rows are already stored.
LIVE = "((o.deadline IS NULL OR o.deadline >= date('now')) AND o.duplicate_of IS NULL)"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def local_date(ts: str) -> date:
    """The calendar date of a stored timestamp, where this machine is.

    Timestamps are stored in UTC, so slicing the first ten characters gives the
    UTC date: a run at 9pm in Illinois reads as tomorrow.
    """
    return datetime.fromisoformat(ts).astimezone().date()


def connect(path: str = "grant-sift.db") -> sqlite3.Connection:
    """Open a connection. Cheap by design: three PRAGMAs and nothing else.

    Every request on the dashboard opens one of these, and the database file
    lives on a shared volume where each extra statement is a network
    round-trip. Schema creation and migrations belong to init(), which runs
    once per process at startup — not here. See issue #25: /api/health used to
    re-run the whole bootstrap per probe, which blew past the 1s liveness
    budget and put the pod in CrashLoopBackOff.
    """
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # WAL lets the web app insert feedback while the nightly job is writing.
    # Under the default rollback journal a reader blocks a writer outright, and
    # the 5 second busy timeout is not enough for a half-hour assess run.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init(path: str = "grant-sift.db") -> None:
    """Create the schema and apply migrations. Call once per process, at
    startup, before anything serves traffic.

    Idempotent, so a second call is harmless — but it is not free, so no
    request path should reach it.
    """
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(sources)")}
        if "zero_streak" not in cols:
            conn.execute("ALTER TABLE sources ADD COLUMN zero_streak INTEGER DEFAULT 0")
            conn.commit()
        ocols = {r["name"] for r in conn.execute("PRAGMA table_info(opportunities)")}
        if "screen" in ocols:
            # A keyword note nothing read. Ingest no longer writes it.
            conn.execute("ALTER TABLE opportunities DROP COLUMN screen")
            conn.commit()
        if "page_url" not in ocols:
            # The page a record was read from: a Research Board /rfp/ page, a
            # CURIOSS list. `url` is the call's own link, which for a relisted
            # call is the funder's, so it cannot say where the listing is.
            conn.execute("ALTER TABLE opportunities ADD COLUMN page_url TEXT")
            conn.commit()
        if "duplicate_of" not in ocols:
            # Another copy of the same call is the one shown; see link_duplicates.
            conn.execute("ALTER TABLE opportunities ADD COLUMN duplicate_of TEXT")
            conn.commit()
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(assessments)")}
        for col in ("match_domain", "match_kind", "summary", "axes_json", "facts_json"):
            if col not in acols:
                conn.execute(f"ALTER TABLE assessments ADD COLUMN {col} TEXT")
                conn.commit()
        if "requeued" not in acols:
            conn.execute("ALTER TABLE assessments ADD COLUMN requeued INTEGER DEFAULT 0")
            conn.commit()
        if "fallback_for" not in acols:
            # NULL on every existing row: they were all scored by whichever
            # model was primary at the time, with no backup involved.
            conn.execute("ALTER TABLE assessments ADD COLUMN fallback_for TEXT")
            conn.commit()
        if "scoring_version" not in acols:
            # Added NULL and left NULL: nothing records which prompt scored
            # an existing row, so "before versioning" is the honest value.
            conn.execute("ALTER TABLE assessments ADD COLUMN scoring_version INTEGER")
            conn.commit()
        fcols = {r["name"] for r in conn.execute("PRAGMA table_info(feedback)")}
        for col in ("aspect", "created_by"):
            if col not in fcols:
                conn.execute(f"ALTER TABLE feedback ADD COLUMN {col} TEXT")
                conn.commit()

        # Opportunities enriched before detail_cache existed already hold the
        # data. Seed from them once so upgrading an existing database does not
        # re-fetch details it already paid for.
        if not conn.execute("SELECT 1 FROM detail_cache LIMIT 1").fetchone():
            conn.execute(
                """INSERT OR IGNORE INTO detail_cache
                     (id, ok, synopsis, award_ceiling, deadline, fetched_at)
                   SELECT id, 1, synopsis, award_ceiling, deadline, ?
                   FROM opportunities
                   WHERE synopsis IS NOT NULL AND TRIM(synopsis) != ''""",
                (now(),),
            )
            conn.commit()
    finally:
        conn.close()


def hash_text(*parts: str) -> str:
    joined = "\x1f".join(p or "" for p in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def synthetic_id(source_url: str, program_name: str) -> str:
    """Stable id for records that carry no id of their own (foundation pages).

    Normalise hard: 'EOSS Cycle 7' and 'Essential Open Source Software (Cycle 7)'
    should not both survive as separate records across runs.
    """
    name = "".join(c.lower() for c in program_name if c.isalnum() or c.isspace())
    name = " ".join(name.split())
    return hash_text(source_url, name)[:20]


_TITLE_PREFIX = re.compile(
    r"^(grants?|funding|awards?|fellowships?|support) (for|to|on) "
    r"(research (on|in) (the )?)?"
)

# NIH appends the activity code and clinical-trial policy to every title it
# posts to grants.gov -- 'NIH Research Software Engineer (RSE) Award (R50
# Clinical Trials Not Allowed)' -- and the lists that relist the call drop it.
# Left on, it held a true match to 0.56 of the long title, under same_call's
# floor. Only a trailing parenthetical made of activity codes and/or that
# policy is taken: '(FRR)' and '(2026)' are left alone.
_NIH_SUFFIX = re.compile(
    r"\s*\(\s*(?:[a-z]{1,2}\d{1,2}[a-z]?(?:\s*[/,&-]\s*|\s+)?)*"
    r"(?:-?\s*(?:clinical trials?|basic experimental studies with humans)[^)]*)?\)\s*$",
    re.I,
)


_FILLER = {"the", "and", "of", "a", "an"}

# One name, two spellings: listings abbreviate what grants.gov spells out
# ('NSF State and Regional Artificial Intelligence Infrastructure Hubs' against
# 'U.S. National Science Foundation State and Regional ...'), or the reverse.
# Applied to the lower-cased, punctuation-free title, longest phrase first.
_SAME_NAME = (
    (r"\bu s national science foundation\b", "nsf"),
    (r"\bnational science foundation\b", "nsf"),
    (r"\bnational institutes of health\b", "nih"),
    (r"\bartificial intelligence\b", "ai"),
    (r"\bsuper ?intelligence\b", "si"),
)


def _same_names(t: str) -> str:
    for pattern, short in _SAME_NAME:
        t = re.sub(pattern, short, t)
    return t


def title_core(title: str, funder: str = "") -> str:
    """A call's name with an aggregator's house style taken off.

    The Illinois Research Board retitles every call it relists: grants.gov's
    'Foundational Research in Robotics' becomes 'Grants for Foundational
    Research in Robotics (FRR)', and Simons' own 'Simons Collaborations in
    Mathematics and the Physical Sciences' loses the funder's name. Strip the
    wrapper, NIH's activity-code suffix, the funder's name and the filler
    words, and spell abbreviated names one way (_SAME_NAME), so the two
    compare.
    """
    t = _NIH_SUFFIX.sub("", title or "")
    t = "".join(c if c.isalnum() else " " for c in t.lower())
    t = _TITLE_PREFIX.sub("", _same_names(" ".join(t.split())))
    t = re.sub(r"^(supporting|core research in|research in|the) ", "", t)
    words = [w for w in t.split() if w not in _FILLER]
    funder = "".join(c if c.isalnum() else " " for c in (funder or "").lower())
    lead = _same_names(" ".join(funder.split())).split()[:1]
    if lead and words[:1] == lead and len(words) > 1:
        words = words[1:]
    return " ".join(words)


def same_call(a: str, b: str) -> bool:
    """Two title_core()s naming one call.

    Titles only. Deadlines cannot confirm a match: grants.gov stores the
    current close date and the aggregator the next cycle, and they disagreed
    on 29 of 43 true matches. Containment is bounded both ways so a short,
    generic title ('Collaborative Research', 'Security and Preparedness')
    cannot swallow a long specific one. 0.65 is measured, not round: true
    matches bottomed out at 0.66 (NSF Geosciences Core Research) and the
    nearest false one, Simons' broad MPS grants against its Collaborations
    in MPS call, sat at 0.62. Revisit with data before moving it.
    """
    if a == b:
        return bool(a)
    short, long_ = sorted((a, b), key=len)
    return len(short) >= 20 and short in long_ and len(short) >= 0.65 * len(long_)


# ---------------------------------------------------------------------------
# One call, many listings
# ---------------------------------------------------------------------------
#
# The same call reaches us from several places at once: grants.gov, the
# funder's own page, the Illinois Research Board, CURIOSS. Each copy is stored
# as it came, and every copy but one is marked duplicate_of the one shown.
# Copies are joined by a KEY both carry -- an identifier, not a resemblance:
#
#   num:<ID>  the funder's opportunity number, from the URL, the title,
#             grants.gov's `number` or the extractor's opportunity_number.
#             Never from the synopsis: NIH synopses name their companion
#             NOFOs ('see PAR-25-123 for the clinical trial required
#             version'), and those are different calls.
#   gg:<id>   a grants.gov record, under either of its URL schemes.
#   sam:<id>  a SAM.gov notice, under any of its URL shapes.
#   url:<u>   the call's own link, normalised.
#
# A number some record holds also joins any record whose link or title names
# it as a whole token, whatever the scheme (see borrowed_numbers).
#
# A key one source holds on differently titled records is an umbrella, not an
# identifier, and joins nothing (see umbrella() in link_duplicates). gg: and
# sam: are exempt: each names exactly one notice, whatever the titles say.
#
# Title similarity (same_call) is the fallback, only for an aggregator's copy
# that no key joined, and only against a non-aggregator's record.
#
# Linked rather than deleted. A wrong merge is undone by clearing one column,
# feedback on either copy stays on a row that exists, and the aggregator's
# copy still says where else the call is listed -- for the Research Board,
# that is how a campus limited submission shows up.

# Patterns run on the upper-cased text. NIH's NOT- notices are left out on
# purpose: a notice ABOUT a call, which an aggregator may link instead of it.
_NUMBERS = re.compile(
    r"\b(?:"
    r"(?:RFA|PAR|PAS|PA|OTA)(?:-[A-Z]{2})?-\d{2}-\d{3}"    # NIH: RFA-OD-24-011, PAR-25-123
    r"|NSF[\s_-]?\d{2}-?\d{3,4}"                          # NSF 24-569, /nsf24569/
    r"|DE-FOA-\d{7}"                                     # DOE
    r"|HR0011[\s-]?\d{2}[\s-]?[A-Z][\s-]?\d{4}"          # DARPA HR001125S0001
    r"|NNH\d{2}[A-Z]{3}\d{3}[A-Z]?"                      # NASA NNH24ZDA001N
    r"|(?:W911NF|N00014|FA\d{4})-\d{2}-[A-Z]-\d{4}"      # ARO, ONR, AFRL
    r")\b"
)

_GRANTS_GOV_LINK = re.compile(
    r"grants\.gov/(?:search-results-detail/|.*[?&]oppid=)(\d+)", re.I)

# A SAM.gov notice, however it is linked: /opp/<id>/view (the API's uiLink),
# /workspace/contract/opp/<id>/view (what a signed-in user copies, and what
# the Research Board links), beta.sam.gov, with or without /view.
_SAM_LINK = re.compile(r"sam\.gov/(?:workspace/contract/)?opp/([0-9a-f]{32})\b", re.I)

_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_[ce]id$|_hs)")


def _number_key(s: str) -> str:
    return "num:" + re.sub(r"[^A-Z0-9]", "", s.upper())


def _numbers(text, whole=False) -> set:
    """Opportunity numbers in `text`. With `whole`, `text` IS an identifier
    (grants.gov's `number`), so a scheme no pattern knows still counts."""
    text = str(text or "").strip()
    found = {_number_key(m) for m in _NUMBERS.findall(text.upper())}
    if whole and not found:
        k = _number_key(text)
        # A real identifier is long, with letters and several digits; '2',
        # 'Cycle 7' and 'N/A' are what a model writes when it has none.
        body = k[4:]
        if (8 <= len(body) <= 40 and re.search(r"[A-Z]", body)
                and len(re.findall(r"\d", body)) >= 2):
            found.add(k)
    return found


def _url_key(url: str):
    """The call's own link, normalised; None for anything that cannot be one.

    Unlike _dedup_key, the query is kept: some funders name the call there
    (?oppId=). Tracking parameters are not, and a site's front page never
    identifies one call.
    """
    u = (url or "").strip()
    m = _GRANTS_GOV_LINK.search(u)
    if m:
        return f"gg:{m.group(1)}"
    m = _SAM_LINK.search(u)
    if m:
        return f"sam:{m.group(1).lower()}"
    if not re.match(r"https?://", u, re.I):
        return None
    parts = urlsplit(u)
    host = parts.netloc.lower().removeprefix("www.")
    path = parts.path.rstrip("/").lower()
    if not host or not path:
        return None
    query = "&".join(sorted(
        p for p in parts.query.split("&")
        if p and not _TRACKING.match(p.split("=")[0].lower())))
    return f"url:{host}{path}" + (f"?{query}" if query else "")


def call_keys(rec) -> set:
    """Every key `rec` carries. Takes an ingest record or a stored row."""
    rec = dict(rec)
    raw = rec.get("raw")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            # Stored raw is cut at 20,000 chars, which can break the JSON.
            raw = {k: m.group(1) for k in ("number", "agencyCode")
                   if (m := re.search(rf'"{k}":\s*"([^"]+)"', raw))}
    raw = raw if isinstance(raw, dict) else {}

    keys = set()
    for ident in (raw.get("number"), raw.get("pubNumber"), raw.get("opportunity_number")):
        if ident:
            keys |= _numbers(ident, whole=True)
    # grants.gov files NSF solicitations under the bare number ('26-512'),
    # which every other copy writes as NSF 26-512 or links as /nsf26-512/.
    # 88 of 132 NSF records carried no number key for it.
    if str(raw.get("agencyCode") or "").upper().startswith("NSF"):
        m = re.fullmatch(r"\s*(\d{2})-(\d{3,4})\s*", str(raw.get("number") or ""))
        if m:
            keys.add(_number_key(f"NSF{m.group(1)}{m.group(2)}"))
    keys |= _numbers(rec.get("title"))
    keys |= _numbers(rec.get("url"))
    u = _url_key(rec.get("url"))
    if u:
        keys.add(u)
    return keys


def save_keys(conn, opp_id: str, keys) -> None:
    conn.execute("DELETE FROM call_keys WHERE opportunity_id = ?", (opp_id,))
    conn.executemany("INSERT INTO call_keys (opportunity_id, key) VALUES (?,?)",
                     [(opp_id, k) for k in sorted(keys)])


def fill_missing_keys(conn, rebuild=False) -> int:
    """Compute keys for rows that have none (all rows, with `rebuild`)."""
    where = "" if rebuild else \
        "WHERE NOT EXISTS (SELECT 1 FROM call_keys k WHERE k.opportunity_id = o.id)"
    rows = conn.execute(f"SELECT o.id, o.title, o.url, o.raw FROM opportunities o {where}").fetchall()
    for r in rows:
        save_keys(conn, r["id"], call_keys(r))
    return len(rows)


def fill_page_urls(conn) -> int:
    """page_url for page-read records stored before the column existed.

    Their id is synthetic_id(page, title), so the page is whichever cached
    page reproduces it. A record no cached page reproduces stays NULL, and is
    shown with its source's own URL instead.
    """
    rows = conn.execute(
        "SELECT id, title FROM opportunities WHERE page_url IS NULL AND id LIKE 'fnd:%'"
    ).fetchall()
    if not rows:
        return 0
    want = {r["id"][4:]: r["title"] for r in rows}
    found = 0
    for (page,) in conn.execute("SELECT url FROM page_cache").fetchall():
        for sid, title in list(want.items()):
            if synthetic_id(page, title) == sid:
                conn.execute("UPDATE opportunities SET page_url = ? WHERE id = ?",
                             (page, f"fnd:{sid}"))
                del want[sid]
                found += 1
    return found


def canonical_id(conn, opp_id: str) -> str:
    """The id shown for this call: itself, or the copy it was folded into.

    A digest sent last week links the id it had then, which may since have
    become a duplicate."""
    row = conn.execute("SELECT duplicate_of FROM opportunities WHERE id = ?",
                       (opp_id,)).fetchone()
    return (row and row["duplicate_of"]) or opp_id


def next_due(conn) -> dict:
    """Shown id -> (date, source), where a folded-in copy names a sooner
    upcoming deadline than the shown copy does.

    The shown copy is the funder's, but its date is not always the one to act
    on. For an NIH parent announcement grants.gov stores when the
    announcement expires (PAR-27-003: 2029-09-26), while the Research Board
    gives the next receipt date or the campus internal deadline for a limited
    submission (2026-11-17). A call is as urgent as its soonest open date.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    out = {}
    for r in conn.execute(
            """SELECT d.duplicate_of AS id, d.deadline, d.source
               FROM opportunities d JOIN opportunities o ON o.id = d.duplicate_of
               WHERE d.deadline >= ? AND (o.deadline IS NULL OR o.deadline > d.deadline)
               ORDER BY d.deadline, d.source""", (today,)):
        out.setdefault(r["id"], (r["deadline"], r["source"]))
    return out


_TOKEN_SPLIT = re.compile(r"[\s/?&=#()\[\],;:]+")


def borrowed_numbers(rows, holders):
    """(id, key) for each number key another record holds that this one's
    link or title names, but no pattern recognised.

    _NUMBERS knows a handful of schemes; grants.gov's `number` covers every
    agency. The Research Board links the grants.gov PDF for a NOAA call
    (.../NOAA-NOS-NCCOS-2026-32934.pdf) and AFRL's (.../NOFOAFRLAFOSR20260001.pdf),
    and neither scheme is a pattern. So the numbers already held are the
    vocabulary: a link or title token that normalises to one of them is it.

    Whole tokens only, never substrings, and only numbers long enough to
    have passed _numbers' whole-identifier rule, so 'TTHP' or '2301' borrow
    nothing.
    """
    known = {k for k in holders if k.startswith("num:") and len(k) >= 12}
    out = set()
    for r in rows:
        text = f"{r['url'] or ''} {r['title'] or ''}"
        for tok in _TOKEN_SPLIT.split(text):
            tok = re.sub(r"\.(pdf|html?|docx?|aspx?)$", "", tok, flags=re.I)
            k = _number_key(tok)
            if k in known and r["id"] not in holders[k]:
                out.add((r["id"], k))
    return sorted(out)


def _tier(source, kinds, aggregators) -> int:
    """Which copy is shown: the funder's API, then the funder's own pages,
    then lists and feeds that relist other funders' calls."""
    if source in aggregators or kinds.get(source) == "feed":
        return 2
    return 0 if kinds.get(source) == "api" else 1


def link_duplicates(conn, aggregators=(), apply=True) -> list:
    """Group copies of one call and mark all but one duplicate_of it.

    Recomputed whole every run, so the answer does not depend on which source
    was read first: a funder's record that arrives after the aggregator's
    takes over at once instead of waiting for the aggregator's next run.

    The copy shown is live before closed -- an aggregator listing next cycle
    must not hide behind last cycle's grants.gov record -- then by tier, then
    the richest. Returns the groups, for the dry run to report.
    """
    aggregators = set(aggregators)
    kinds = {r["name"]: r["kind"] for r in conn.execute("SELECT name, kind FROM sources")}
    rows = {r["id"]: r for r in conn.execute(
        """SELECT id, source, title, agency, url, deadline, synopsis, award_ceiling,
                  first_seen, duplicate_of FROM opportunities""")}
    holders = {}
    for r in conn.execute("SELECT key, opportunity_id FROM call_keys"):
        if r["opportunity_id"] in rows:
            holders.setdefault(r["key"], []).append(r["opportunity_id"])
    for i, k in borrowed_numbers(rows.values(), holders):
        holders[k].append(i)

    parent = {}

    def find(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    cores = {i: title_core(r["title"], r["agency"]) for i, r in rows.items()}

    def umbrella(ids):
        # One source holding a key on records with different titles: the key
        # names more than one call. NASA files every ROSES element under one
        # number (NNH25ZDA001N on eleven grants.gov records), and a funder page
        # with several calls hands each the page's own URL. Same-titled
        # records sharing a key -- grants.gov's forecast and its posting --
        # are one call and stay joined.
        by_source = {}
        for i in ids:
            by_source.setdefault(rows[i]["source"], []).append(i)
        return any(not same_call(cores[g[0]], cores[j])
                   for g in by_source.values() for j in g[1:])

    joined = {}                                   # id -> the keys that joined it
    for key, ids in holders.items():
        if len(ids) < 2 or (not key.startswith(("gg:", "sam:")) and umbrella(ids)):
            continue
        for i in ids:
            joined.setdefault(i, set()).add(key)
            parent[find(i)] = find(ids[0])

    primaries = [(cores[i], i) for i, r in rows.items()
                 if r["source"] not in aggregators and cores[i]]
    for i, r in rows.items():
        if r["source"] not in aggregators or i in joined:
            continue
        for p_core, p in primaries:
            if same_call(cores[i], p_core):
                joined.setdefault(i, set()).add(f"title:{p}")
                joined.setdefault(p, set()).add(f"title:{i}")
                parent[find(i)] = find(p)
                break

    groups = {}
    for i in joined:
        groups.setdefault(find(i), []).append(i)

    today = datetime.now(timezone.utc).date().isoformat()

    def rank(i):
        r = rows[i]
        return (r["deadline"] is not None and r["deadline"] < today,
                _tier(r["source"], kinds, aggregators),
                -len(r["synopsis"] or ""), r["deadline"] is None,
                r["award_ceiling"] is None, r["first_seen"] or "", i)

    out, want = [], {}
    for members in groups.values():
        members.sort(key=rank)
        canon = members[0]
        for m in members[1:]:
            want[m] = canon
        out.append({"canonical": canon, "members": members,
                    "keys": sorted(set().union(*(joined[m] for m in members)))})

    if apply:
        stale = [(None, i) for i, r in rows.items()
                 if r["duplicate_of"] and i not in want]
        moved = [(c, i) for i, c in want.items() if rows[i]["duplicate_of"] != c]
        conn.executemany("UPDATE opportunities SET duplicate_of = ? WHERE id = ?",
                         stale + moved)
    return out


def upsert_opportunity(conn: sqlite3.Connection, rec: dict) -> bool:
    """Insert or refresh one opportunity. Returns True if new or materially changed."""
    ts = now()
    content_hash = hash_text(rec.get("title"), rec.get("synopsis"), rec.get("deadline"))
    existing = conn.execute(
        "SELECT content_hash FROM opportunities WHERE id = ?", (rec["id"],)
    ).fetchone()

    if existing is None:
        conn.execute(
            """INSERT INTO opportunities
               (id, source, external_id, kind, title, synopsis, agency, url,
                page_url, deadline, award_ceiling, indirect_cap,
                content_hash, first_seen, last_seen, raw)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                rec["id"], rec["source"], rec.get("external_id"),
                rec.get("kind", "solicitation"), rec["title"], rec.get("synopsis"),
                rec.get("agency"), rec.get("url"), rec.get("page_url") or rec.get("url"),
                rec.get("deadline"),
                rec.get("award_ceiling"), rec.get("indirect_cap"),
                content_hash,
                ts, ts, json.dumps(rec.get("raw", {}))[:20000],
            ),
        )
        return True

    # A search response is thinner than a detail fetch: grants.gov search2
    # returns no description and no award ceiling. Letting a later thin record
    # blank out an enriched one would both lose the data and change
    # content_hash every day, deleting the assessment and re-spending on the
    # model each run. So keep the richer value and hash what is actually stored.
    stored = conn.execute(
        """SELECT synopsis, deadline, award_ceiling, indirect_cap
           FROM opportunities WHERE id = ?""", (rec["id"],)
    ).fetchone()
    merged = {k: (rec.get(k) or stored[k])
              for k in ("synopsis", "deadline", "award_ceiling", "indirect_cap")}
    content_hash = hash_text(rec.get("title"), merged["synopsis"], merged["deadline"])

    changed = existing["content_hash"] != content_hash
    conn.execute(
        """UPDATE opportunities
           SET last_seen=?, title=?, synopsis=?, deadline=?, agency=?, url=?,
               page_url=?, award_ceiling=?, indirect_cap=?, content_hash=?
           WHERE id=?""",
        (
            ts, rec["title"], merged["synopsis"], merged["deadline"],
            rec.get("agency"), rec.get("url"), rec.get("page_url") or rec.get("url"),
            merged["award_ceiling"],
            merged["indirect_cap"], content_hash, rec["id"],
        ),
    )
    if changed:
        # Content moved on, so the old assessment no longer describes this record.
        conn.execute("DELETE FROM assessments WHERE opportunity_id = ?", (rec["id"],))
    return changed


def detail_cached(conn, opp_id: str, retry_failed_after_days: int = 7):
    """Return the cached detail for an opportunity, or None if it needs fetching.

    Keyed by opportunity id rather than by the opportunities table, so it
    outlives a record that closes or is pruned. Without it every grants.gov
    listing would be re-fetched every morning: about a thousand requests a day.

    A failed fetch is cached too, so one bad id does not get retried daily, but
    it expires after `retry_failed_after_days` in case the failure was
    transient.
    """
    row = conn.execute(
        """SELECT ok, synopsis, award_ceiling, deadline, fetched_at
           FROM detail_cache WHERE id = ?""", (opp_id,)
    ).fetchone()
    if row is None:
        return None
    if not row["ok"]:
        try:
            age = (datetime.now(timezone.utc)
                   - datetime.fromisoformat(row["fetched_at"])).days
        except (TypeError, ValueError):
            return None
        return {} if age < retry_failed_after_days else None
    return {k: row[k] for k in ("synopsis", "award_ceiling", "deadline")}


def save_detail(conn, opp_id: str, detail: dict, ok: bool = True):
    conn.execute(
        """INSERT INTO detail_cache (id, ok, synopsis, award_ceiling, deadline, fetched_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
             ok=excluded.ok, synopsis=excluded.synopsis,
             award_ceiling=excluded.award_ceiling, deadline=excluded.deadline,
             fetched_at=excluded.fetched_at""",
        (opp_id, 1 if ok else 0, detail.get("synopsis"), detail.get("award_ceiling"),
         detail.get("deadline"), now()),
    )


def stale_undated(conn, source: str, older_than_days: int = 7):
    """Stored, undated records of `source` whose detail is older than the window.

    An undated record counts as rolling, and so as live, forever. Its detail
    was fetched once, when it was first seen, so a call archived since then is
    never noticed: it also drops out of the search results, and nothing else
    looks at it again (issue #34). These are the rows worth re-asking about.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat(timespec="seconds")
    return conn.execute(
        """SELECT o.id, o.external_id FROM opportunities o
           LEFT JOIN detail_cache d ON d.id = o.id
           WHERE o.source = ? AND o.deadline IS NULL AND o.external_id IS NOT NULL
             AND (d.fetched_at IS NULL OR d.fetched_at < ?)""",
        (source, cutoff),
    ).fetchall()


def missing_detail(conn, source: str, retry_failed_after_days: int = 7):
    """Shown, live records of `source` whose detail was never fetched, or
    whose failed fetch is old enough to retry; soonest deadline first.

    For a source whose detail fetch is rationed (sam.gov), so the requests
    left on a day without a search go to the calls a reader can still act on.
    """
    cutoff = (datetime.now(timezone.utc)
              - timedelta(days=retry_failed_after_days)).isoformat(timespec="seconds")
    return conn.execute(
        f"""SELECT o.* FROM opportunities o
            LEFT JOIN detail_cache d ON d.id = o.id
            WHERE o.source = ? AND o.external_id IS NOT NULL AND {LIVE}
              AND (d.id IS NULL OR (d.ok = 0 AND d.fetched_at < ?))
            ORDER BY o.deadline IS NULL, o.deadline, o.id""",
        (source, cutoff),
    ).fetchall()


def set_deadline(conn, opp_id: str, deadline: str):
    """Give a stored record the deadline a re-check found.

    Rehashes with it, so the next upsert does not see the new deadline as
    changed content and delete the assessment: the description is the same,
    and the score still describes it.
    """
    row = conn.execute(
        "SELECT title, synopsis FROM opportunities WHERE id = ?", (opp_id,)
    ).fetchone()
    if row is None:
        return
    conn.execute(
        "UPDATE opportunities SET deadline = ?, content_hash = ? WHERE id = ?",
        (deadline, hash_text(row["title"], row["synopsis"], deadline), opp_id),
    )


def needs_detail(conn, opp_id: str) -> bool:
    """True when we have never stored a description for this opportunity.

    Gates the per-opportunity detail fetch so it happens once in the life of a
    record rather than every morning.
    """
    row = conn.execute(
        "SELECT synopsis FROM opportunities WHERE id = ?", (opp_id,)
    ).fetchone()
    return row is None or not (row["synopsis"] or "").strip()


def record_source_run(conn, name, kind, url, ok, yielded=0, error=None, unchanged=False):
    """Record one source run, maintaining the consecutive zero-yield streak.

    Done in Python rather than a CASE expression because the streak depends on
    the previous row, and getting that wrong is how the stale banner goes quiet.

    `unchanged` means the page hashed the same as last time, so nothing was
    re-read. That is NOT a zero yield, and counting it as one was a real bug:
    every page that sits still -- which is most of them, most weeks -- built a
    streak and got flagged stale after three runs. A banner that cries wolf on
    healthy sources is worse than no banner, because the one case it exists to
    catch (Gates, Wellcome: a live fetch that parses and contains no calls)
    then arrives among the false alarms.
    """
    ts = now()
    prev = conn.execute(
        "SELECT zero_streak, last_yield FROM sources WHERE name = ?", (name,)
    ).fetchone()
    prev_streak = (prev["zero_streak"] or 0) if prev else 0

    if not ok:
        streak = prev_streak          # a hard failure is already visible via last_error
    elif unchanged:
        streak = prev_streak          # not re-read, so nothing was learned either way
        yielded = (prev["last_yield"] or 0) if prev else 0
    elif yielded == 0:
        streak = prev_streak + 1      # succeeded and returned nothing: the quiet failure
    else:
        streak = 0

    conn.execute(
        """INSERT INTO sources
             (name, kind, url, last_run, last_success, last_yield, zero_streak, last_error)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(name) DO UPDATE SET
             kind=excluded.kind,
             url=excluded.url,
             last_run=excluded.last_run,
             last_success=CASE WHEN ? THEN excluded.last_success ELSE sources.last_success END,
             last_yield=excluded.last_yield,
             zero_streak=excluded.zero_streak,
             last_error=excluded.last_error""",
        (name, kind, url, ts, ts if ok else None, yielded, streak, error, 1 if ok else 0),
    )
    # The next source starts with network fetches. Left open, this write held
    # SQLite's one write lock through them, and dashboard saves failed with
    # "database is locked" (#90).
    conn.commit()


def page_changed(conn, url: str, text: str) -> bool:
    """Hash before you spend. Skip the model call when a page has not moved.

    Read only. The hash is stored by record_page once the page has been read.
    Storing it here (#90) held the write lock across every fetch and model
    call that followed, minutes for a sitemap, and marked a page whose
    extraction then failed as read, so it was skipped until the page changed.
    """
    row = conn.execute("SELECT content_hash FROM page_cache WHERE url = ?", (url,)).fetchone()
    return row is None or row["content_hash"] != hash_text(text)


def record_page(conn, url: str, text: str) -> None:
    """Remember a page as read, after its calls were extracted.

    Commits at once, so the write lock is never held into the next fetch or
    model call. That also commits the llm_events row an extraction on a
    backup model leaves behind.
    """
    conn.execute(
        """INSERT INTO page_cache (url, content_hash, fetched_at) VALUES (?,?,?)
           ON CONFLICT(url) DO UPDATE SET content_hash=excluded.content_hash,
                                          fetched_at=excluded.fetched_at""",
        (url, hash_text(text), now()),
    )
    conn.commit()


def unassessed(conn, limit: int = 200):
    """Records with no assessment yet, or one feedback asked to redo, newest
    first. Closed calls excluded.

    This used to merely sort closed calls last so that nothing was permanently
    skipped. That was the wrong trade: every one of these rows is a paid model
    call producing a score and a roster match for a deadline that has already
    passed, and once assessed it is never revisited, so the spend buys a row
    nobody can act on. The ordering only delayed the bill.

    Nothing is lost by skipping them. The row stays in opportunities either
    way, and a call that closed before it was ever scored has no verdict worth
    recording. A row whose deadline passes AFTER it was assessed keeps its
    assessment; this only declines to start new ones.
    """
    return conn.execute(
        f"""SELECT o.* FROM opportunities o
           LEFT JOIN assessments a ON a.opportunity_id = o.id
           WHERE (a.opportunity_id IS NULL OR a.requeued = 1) AND {LIVE}
           ORDER BY o.first_seen DESC
           LIMIT ?""",
        (limit,),
    ).fetchall()


def save_assessment(conn, opp_id: str, a: dict, model: str, input_hash: str,
                    fallback_for: str | None = None, scoring_version: int | None = None):
    """fallback_for: the primary model, when `model` is a backup that stood
    in for it. Replacing the row clears it, so a re-score on the primary
    takes the record out of the fallback count.

    scoring_version: llm.SCORING_VERSION, passed in rather than imported so
    this module stays free of the model layer."""
    conn.execute(
        """INSERT OR REPLACE INTO assessments
           (opportunity_id, score, category, rationale, match_name, match_kind,
            match_domain, match_project, match_status, match_rationale,
            summary, axes_json, facts_json, model, input_hash, assessed_at,
            fallback_for, scoring_version)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            opp_id, a.get("score") if a.get("score") is not None else 0,
            a.get("category") or profile.PROFILE["scoring"]["categories"][-1]["id"], a.get("rationale"),
            a.get("match_name"), a.get("match_kind"), a.get("match_domain"),
            a.get("match_project"), a.get("match_status"),
            a.get("match_rationale"), a.get("summary"),
            # Stored as NULL rather than "{}" when the model omits them, so
            # "this model did not answer" stays distinguishable from "it
            # answered with nothing", which is what the backfill query keys on.
            json.dumps(a["axes"]) if a.get("axes") else None,
            json.dumps(a["facts"]) if a.get("facts") else None,
            model, input_hash, now(), fallback_for, scoring_version,
        ),
    )


def record_llm_event(conn, primary: str, used: str, path: str, kind: str = "fallback"):
    conn.execute(
        """INSERT INTO llm_events (kind, primary_model, used_model, path, created_at)
           VALUES (?,?,?,?,?)""", (kind, primary, used, path, now()))


def scoring_breakdown(conn):
    """Live assessed calls by model x scoring version, biggest first, with
    how many of each a backup scored."""
    rows = conn.execute(
        f"""SELECT a.model, a.scoring_version, COUNT(*) c,
                   SUM(a.fallback_for IS NOT NULL) fb, MAX(a.assessed_at) latest
              FROM opportunities o JOIN assessments a ON a.opportunity_id = o.id
             WHERE {LIVE}
             GROUP BY a.model, a.scoring_version
             ORDER BY c DESC, a.model""").fetchall()
    return [{"model": r["model"], "scoring_version": r["scoring_version"],
             "count": r["c"], "fallback": r["fb"] or 0, "latest": r["latest"]}
            for r in rows]


def fallback_scored(conn):
    """Live records a backup model scored, by model: {"count", "by_model",
    "primary"}. The dashboard's banner and the Scoring panel read this."""
    rows = conn.execute(
        f"""SELECT a.model, a.fallback_for, COUNT(*) c
              FROM opportunities o JOIN assessments a ON a.opportunity_id = o.id
             WHERE a.fallback_for IS NOT NULL AND {LIVE}
             GROUP BY a.model, a.fallback_for ORDER BY c DESC""").fetchall()
    return {"count": sum(r["c"] for r in rows),
            "by_model": [{"model": r["model"], "instead_of": r["fallback_for"],
                          "count": r["c"]} for r in rows]}


def stale_sources(conn, days: int = 30, zero_runs: int = 3):
    """A source that quietly stops yielding is the real failure mode, not a crash.

    Three ways to be stale, not one:
      - never succeeded
      - last success older than `days`
      - succeeded `zero_runs` times in a row while returning nothing. A fresh
        last_success with an empty list is the case that used to hide: the NSF
        adapter and any bot-walled page report success and vanish from view.
        Requiring a streak keeps a genuinely quiet week from crying wolf.
    """
    return conn.execute(
        """SELECT name, last_success, last_error, last_yield, zero_streak
           FROM sources
           WHERE last_success IS NULL
              OR julianday('now') - julianday(last_success) > ?
              OR zero_streak >= ?""",
        (days, zero_runs),
    ).fetchall()


def prune_expired(conn, grace_days: int = 30):
    """Delete opportunities whose deadline passed more than `grace_days` ago.

    NOT called by default. Nothing fetched is discarded, so a closed call stays
    in the database and on the dashboard marked "passed"; the record of what was
    once open is the point. Call this by hand, or set GRANT_SIFT_PRUNE_DAYS, if
    the table ever actually grows uncomfortable.

    Two deliberate exclusions:

    Anything with feedback is kept regardless of age. few_shot_corrections
    INNER JOINs opportunities, so deleting a row that carries a thumbs up or
    down would silently drop that hard case from every future prompt. The
    calibration corpus is the one thing here that cannot be re-fetched.

    Rolling calls (deadline IS NULL) are never pruned. The tempting rule is to
    drop them once last_seen goes stale, but a broken source stops updating
    last_seen for everything it carries, so that rule would quietly delete a
    source's whole catalogue on the day it breaks.
    """
    cutoff = (date.today() - timedelta(days=grace_days)).isoformat()
    ids = [r["id"] for r in conn.execute(
        """SELECT o.id FROM opportunities o
           WHERE o.deadline IS NOT NULL AND o.deadline < ?
             AND NOT EXISTS (SELECT 1 FROM feedback f WHERE f.opportunity_id = o.id)""",
        (cutoff,),
    )]
    if not ids:
        return 0
    marks = ",".join("?" * len(ids))
    # detail_cache is deliberately NOT cleared. It is the ledger that records
    # which ids have already been fetched, so dropping a row here would make
    # the next run re-fetch a grant we just pruned, prune it again, and repeat
    # every morning. The rows are tiny; the requests are not.
    for table, col in (("assessments", "opportunity_id"), ("sent_log", "opportunity_id"),
                       ("call_keys", "opportunity_id"), ("opportunities", "id")):
        conn.execute(f"DELETE FROM {table} WHERE {col} IN ({marks})", ids)
    return len(ids)


def latest_feedback(conn):
    """The current verdict per opportunity: one row each, most recent wins.

    Deduplicated because the prompt window is small and a call rated
    repeatedly used to evict every other lesson. Nineteen clicks on one
    solicitation filled all twelve slots with the same sentence.
    """
    return conn.execute(
        """SELECT f.opportunity_id, f.verdict, f.aspect, f.note, f.created_at,
                  f.created_by, o.title, a.score, a.category, a.match_name
           FROM feedback f
           JOIN (SELECT opportunity_id, MAX(id) mid
                 FROM feedback GROUP BY opportunity_id) t
             ON t.mid = f.id
           JOIN opportunities o ON o.id = f.opportunity_id
           LEFT JOIN assessments a ON a.opportunity_id = f.opportunity_id
           ORDER BY f.created_at DESC"""
    ).fetchall()


def human_verdicts(conn):
    """opportunity_id -> the current human verdict, for ranking and digests.

    Applied with no model call. A person saying "not for us" outranks a score,
    so it takes effect the moment it is recorded instead of waiting for the
    next pass.
    """
    return {
        r["opportunity_id"]: {"verdict": r["verdict"], "aspect": r["aspect"],
                              "note": r["note"], "by": r["created_by"]}
        for r in latest_feedback(conn)
    }


def few_shot_corrections(conn, limit: int = 12, confirmations: int = 3):
    """Calibration examples for the next classification prompt.

    Three changes from taking the newest twelve rows:

    Deduplicated per opportunity, so one heavily rated call cannot crowd out
    everything else.

    Ordered by how far apart the model and the reviewer were, not by recency. A
    thumbs-down on a 95 teaches more than one on a 61, and recency ordering
    buried the strong signals behind whatever was clicked last.

    Agreement is included, capped at `confirmations`. A thumbs-up on a
    correctly high score used to be discarded as uninformative, which made most
    clicks no-ops. A few anchors also stop the prompt reading as nothing but
    complaints, which on its own drags scores downward.
    """
    disagreements, agreements = [], []
    for r in latest_feedback(conn):
        score = r["score"]
        if score is None:
            continue
        if r["verdict"] == "down":
            bucket = disagreements if score >= 50 else agreements
            bucket.append((score, r))
        else:
            bucket = disagreements if score < 70 else agreements
            bucket.append((100 - score, r))
    disagreements.sort(key=lambda x: -x[0])
    agreements.sort(key=lambda x: -x[0])
    return ([r for _, r in disagreements[:limit]]
            + [r for _, r in agreements[:confirmations]])


def roster_additions(conn):
    """Dashboard-added roster entries, in the roster's own shape.

    Merged with config/roster.yaml at assessment time so the model sees one
    roster. Never written back into that file: it is the reviewed baseline and
    carries comments an automated writer would destroy.

    Emitted with a `projects` list like every other party, because that list is
    what decides which section of the prompt an entry lands in. Returning the
    old flat shape put a dashboard-added collaboration under "we have NOT
    worked with them" while its own status said warm.
    """
    out = []
    for r in conn.execute(
        """SELECT id, domain, collaborator, project, years, our_role, funders,
                  status, notes, created_by, created_at
           FROM roster_entries WHERE retired = 0 ORDER BY created_at"""
    ):
        origin = ("added via the dashboard by " + r["created_by"]) if r["created_by"] \
                 else "added via the dashboard"
        projects = []
        if r["project"]:
            projects.append({
                "title": r["project"],
                "years": r["years"] or "",
                "our_role": r["our_role"] or "",
                "funders": [f.strip() for f in (r["funders"] or "").split(",")
                            if f.strip()],
            })
        out.append({
            "id": r["id"],
            "origin": "dashboard",
            "created_by": r["created_by"],
            "created_at": r["created_at"],
            "name": r["collaborator"],
            "areas": [a.strip() for a in (r["domain"] or "").split(",") if a.strip()],
            "projects": projects,
            # An entry with a project would otherwise derive to warm on the
            # strength of a form nobody has reviewed. Carrying the typed status
            # keeps `cold` meaningful as "unreviewed".
            "status": r["status"] or "cold",
            "notes": (r["notes"] + ". " + origin) if r["notes"] else origin,
        })
    return out


def _dedup_key(url: str) -> str:
    """Normalised URL, the thing source uniqueness is actually about.

    Two people adding the same foundation will not type the same string:
    http vs https, a www, a trailing slash, a tracking query. Comparing raw
    URLs would let all of those in as separate sources and fetch the page
    four times a week.
    """
    u = (url or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = u.split("?")[0].split("#")[0]
    return u.rstrip("/")


def source_additions(conn):
    """Dashboard-added sources, shaped like the sources.yaml entries."""
    return [
        {"id": r["id"], "name": r["name"], "url": r["url"], "kind": r["kind"],
         "cadence": r["cadence"] or "weekly", "notes": r["notes"],
         "created_by": r["created_by"], "created_at": r["created_at"],
         "origin": "dashboard"}
        for r in conn.execute(
            """SELECT id, name, url, kind, cadence, notes, created_by, created_at
               FROM source_entries WHERE retired = 0 ORDER BY created_at""")
    ]


def source_exists(conn, url: str):
    """The dashboard-added half of the duplicate check. Returns the row or None."""
    return conn.execute(
        "SELECT id, name, url, retired FROM source_entries WHERE dedup_key = ?",
        (_dedup_key(url),)).fetchone()


def add_source_entry(conn, entry: dict, created_by=None) -> int:
    conn.execute(
        """INSERT INTO source_entries
             (name, url, kind, cadence, notes, dedup_key, created_by, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (entry["name"], entry["url"], entry.get("kind") or "page",
         entry.get("cadence") or "weekly", entry.get("notes"),
         _dedup_key(entry["url"]), created_by, now()),
    )
    conn.commit()
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def add_roster_entry(conn, entry: dict, created_by=None) -> int:
    conn.execute(
        """INSERT INTO roster_entries
             (domain, collaborator, project, years, our_role, funders,
              status, notes, created_by, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (entry["domain"], entry["collaborator"], entry.get("project"),
         entry.get("years"), entry.get("our_role"), entry.get("funders"),
         entry.get("status") or "cold", entry.get("notes"), created_by, now()),
    )
    # Without this the insert is rolled back when the caller closes the
    # connection, after the API has already answered ok with the new id.
    conn.commit()
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def staff_additions(conn):
    """Dashboard-added staff, shaped like the config/staff.yaml entries."""
    return [
        {"id": r["id"], "as_written": r["as_written"], "name": r["name"],
         "email": r["email"], "title": r["title"], "office": r["office"],
         "note": r["note"], "created_by": r["created_by"],
         "created_at": r["created_at"], "origin": "dashboard"}
        for r in conn.execute(
            """SELECT id, as_written, name, email, title, office, note,
                      created_by, created_at
               FROM staff_entries WHERE retired = 0 ORDER BY created_at""")
    ]


def staff_exists(conn, email: str):
    """The dashboard-added half of the duplicate check. Returns the row or None."""
    return conn.execute(
        "SELECT id, name, email, retired FROM staff_entries WHERE email = ?",
        ((email or "").strip().lower(),)).fetchone()


def add_staff_entry(conn, entry: dict, created_by=None) -> int:
    conn.execute(
        """INSERT INTO staff_entries
             (as_written, name, email, title, office, note, created_by, created_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (entry.get("as_written") or entry["name"], entry["name"],
         entry["email"].strip().lower(), entry.get("title"), entry.get("office"),
         entry.get("note"), created_by, now()),
    )
    conn.commit()
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def list_feeds_for_email(conn, email: str) -> list[str]:
    return [
        r["feed"]
        for r in conn.execute(
            "SELECT feed FROM subscribers WHERE email = ? ORDER BY feed", (email,)
        )
    ]


def set_subscriptions(conn, email: str, feeds: list[str]) -> list[str]:
    """Replace this address's feed list. Empty feeds unsubscribes entirely."""
    email = email.strip().lower()
    feeds = sorted({f.strip() for f in feeds if f and f.strip()})
    conn.execute("DELETE FROM subscribers WHERE email = ?", (email,))
    ts = now()
    for feed in feeds:
        conn.execute(
            "INSERT INTO subscribers (email, feed, created_at) VALUES (?,?,?)",
            (email, feed, ts),
        )
    conn.commit()
    return feeds
