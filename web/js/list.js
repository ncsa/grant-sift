// The calls list: filter state, the query, paging and the filter controls.

// Search, filters, sort and paging are the server's (/api/opportunities,
// grant_sift/catalogue.py): the page, the API and the MCP tools share one
// implementation. SEEN keeps every row this tab has been sent, so Idea match
// can name a recommended call that is not on the page being shown.
let SEEN = new Map(), ACTIVE = new Set(), QUERY = "", SORT = "score", AREA = "", FUNDER = "";
let SORT_CHOSEN = false;
const PERSONAL = ["via-me", "my-sources", "my-digests"];
let DL_FROM = "", DL_TO = "", DL_MIN = "", DL_MAX = "";
// Award bounds in USD, "Added" as a number of days back, and the match pickers.
let AW_MIN = "", AW_MAX = "", POSTED_DAYS = "", M_KIND = "", M_STATUS = "";
// Minimum fit score, on the same bands as the Fit badge on each row.
let MIN_FIT = "";
// One of our people (their address, or name with none on file) and one roster
// party (by name). Sent as their own params: roster names carry commas.
let STAFF_F = "", PARTY = "";
let PAGE = 1, PAGE_SIZE = 25;

function deadlineRangeLabel() {
  if (!DL_FROM && !DL_TO) return "";
  if (DL_FROM && DL_TO) return ` due ${shortDate(DL_FROM)}–${shortDate(DL_TO)}`;
  if (DL_FROM) return ` due from ${shortDate(DL_FROM)}`;
  return ` due by ${shortDate(DL_TO)}`;
}

function awardRangeLabel() {
  if (AW_MIN && AW_MAX) return `award ${usd(AW_MIN)}–${usd(AW_MAX)}`;
  if (AW_MIN) return `award ${usd(AW_MIN)}+`;
  if (AW_MAX) return `award up to ${usd(AW_MAX)}`;
  return "";
}

// "Past N days" as the ISO date the server compares first_seen against.
// Local date, as the deadline pickers are.
function postedSince() {
  if (!POSTED_DAYS) return "";
  const d = new Date();
  d.setDate(d.getDate() - Number(POSTED_DAYS));
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

// How many filters inside the folded Advanced search section are on, so a
// closed section still says it is narrowing the list.
const ADV_CHIPS = ["rolling", "-voted-down"];
function paintAdvancedCount() {
  const n = [MIN_FIT, DL_FROM || DL_TO, AW_MIN || AW_MAX, POSTED_DAYS, M_KIND, M_STATUS,
             STAFF_F, PARTY]
    .filter(Boolean).length + ADV_CHIPS.filter(f => ACTIVE.has(f)).length;
  const el = document.getElementById("adv-count");
  el.textContent = n;
  el.hidden = !n;
  el.setAttribute("aria-label", `${n} on`);
}

// Is anything narrowing the list? Sort is not a filter, and Idea match has
// its own off switch, so neither counts.
function anyFilter() {
  return !!(QUERY || AREA || FUNDER || DL_FROM || DL_TO || MIN_FIT || AW_MIN || AW_MAX
            || POSTED_DAYS || M_KIND || M_STATUS || STAFF_F || PARTY || ACTIVE.size);
}

// Back to every open call: the search box, every picker and every chip.
function clearFilters() {
  QUERY = AREA = FUNDER = DL_FROM = DL_TO = MIN_FIT = "";
  AW_MIN = AW_MAX = POSTED_DAYS = M_KIND = M_STATUS = STAFF_F = PARTY = "";
  clearTimeout(QUERY_TIMER);
  for (const id of ["q", "area", "funder", "dl-from", "dl-to", "fit", "award-min", "award-max",
                    "posted", "match-kind", "match-status", "staff-pick", "party-pick"]) {
    document.getElementById(id).value = "";
  }
  for (const id of ["award-min", "award-max"]) {
    for (const o of document.getElementById(id).options) o.disabled = false;
  }
  syncDateBounds();
  ACTIVE.clear();
  document.querySelectorAll(".chip[data-filter]").forEach(c => c.setAttribute("aria-pressed", "false"));
  if (!SORT_CHOSEN) {
    SORT = "score";
    document.getElementById("sort").value = SORT;
  }
  PAGE = 1;
  render();
}

function queryParams() {
  paintAdvancedCount();
  document.getElementById("clear-filters").hidden = !anyFilter();
  const p = new URLSearchParams({ sort: SORT, page: PAGE, page_size: PAGE_SIZE });
  if (QUERY) p.set("q", QUERY);
  if (AREA) p.set("area", AREA);
  if (FUNDER) p.set("funder", FUNDER);
  if (DL_FROM) p.set("deadline_from", DL_FROM);
  if (DL_TO) p.set("deadline_to", DL_TO);
  if (MIN_FIT) p.set("min_score", MIN_FIT);
  if (AW_MIN) p.set("min_award", AW_MIN);
  if (AW_MAX) p.set("max_award", AW_MAX);
  if (POSTED_DAYS) p.set("posted_since", postedSince());
  if (M_KIND) p.set("match_kind", M_KIND);
  if (M_STATUS) p.set("match_status", M_STATUS);
  if (STAFF_F) p.append("staff", STAFF_F);
  if (PARTY) p.append("roster_contact", PARTY);
  if (ACTIVE.size) p.set("filters", [...ACTIVE].join(","));
  return p;
}

let RENDER_SEQ = 0;

async function render() {
  // Typing fires a query per keystroke; only the newest answer may paint, or
  // a slow early response would overwrite the results for what was typed last.
  const seq = ++RENDER_SEQ;
  const idea = ideaView();
  paintIdeaRec(null);
  if (idea && !idea.items.length) {
    document.getElementById("tally").innerHTML = "";
    document.getElementById("list").innerHTML = ideaEmptyHTML();
    paintPager("pager", 1, 0, PAGE_SIZE);
    return;
  }
  // Idea match asks for its matched calls by id, every one in a single page,
  // through the same filters: the server narrows, and the ranking by fit to
  // the idea and the paging happen here, since the server has no idea to
  // rank by. A shortlist is at most FOCUS_SHORTLIST (50) calls.
  const params = queryParams();
  if (idea) {
    params.set("ids", idea.items.map(i => i.id).join(","));
    params.set("page", 1);
    params.set("page_size", 200);
  }
  let data;
  try {
    const r = await fetch("api/opportunities?" + params);
    data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || `search failed (${r.status})`);
  } catch (e) {
    if (seq !== RENDER_SEQ) return;
    document.getElementById("list").innerHTML =
      `<li class="empty"><b>Could not load calls.</b> ${esc(String(e.message || e))}</li>`;
    return;
  }
  if (seq !== RENDER_SEQ) return;
  data.opportunities.forEach(o => SEEN.set(o.id, o));
  if (idea) {
    let hits = data.opportunities;
    if (SORT === "score") {
      const rank = new Map(idea.items.map((it, n) => [it.id, n]));
      hits = [...hits].sort((a, b) => rank.get(a.id) - rank.get(b.id));
    }
    const pages = Math.max(1, Math.ceil(hits.length / PAGE_SIZE));
    PAGE = Math.max(1, Math.min(PAGE, pages));
    data = { ...data, total: hits.length, page: PAGE, pages,
             opportunities: hits.slice((PAGE - 1) * PAGE_SIZE, PAGE * PAGE_SIZE) };
  } else {
    PAGE = data.page;
  }

  // In Idea match the count is the matched set against the whole catalogue;
  // filters then say how many of the matches they leave.
  const narrowed = idea && data.total !== idea.items.length;
  const ctx = [
    idea ? (narrowed ? `${data.total} with these filters` : "")
      : data.total !== data.of ? `of ${data.of} open` : "",
    AREA ? `in "${shortArea(AREA)}"` : "",
    deadlineRangeLabel().trim(),
    MIN_FIT ? `fit ${MIN_FIT}+` : "",
    awardRangeLabel(),
    POSTED_DAYS ? `added in the past ${POSTED_DAYS} days` : "",
    STAFF_F ? `via ${staffName(STAFF_F)}` : "",
    PARTY ? `matched to ${PARTY}` : "",
    data.total ? `Page ${data.page} of ${data.pages}` : "",
  ].filter(Boolean).join(" · ");
  const cnt = idea
    ? `${idea.items.length} of ${data.of} open ${data.of === 1 ? "call fits" : "calls fit"} your idea`
    : `${data.total} ${data.total === 1 ? "call" : "calls"}`;
  document.getElementById("tally").innerHTML =
    `<span class="cnt">${esc(cnt)}</span>` + (ctx ? `<span class="ctx">${esc(ctx)}</span>` : "");

  const byId = idea ? new Map(idea.items.map(it => [it.id, it])) : null;
  document.getElementById("list").innerHTML = data.opportunities.length
    ? data.opportunities.map(o => rowHTML(o, idea ? { idea: byId.get(o.id) } : {})).join("")
    : idea
      ? `<li class="empty"><b>None of the matches pass those filters.</b>
           Clear a filter to see the rest of the ${idea.items.length}.</li>`
      : `<li class="empty"><b>Nothing matches those filters.</b>
           Clear a filter, or widen the search.</li>`;
  if (idea) paintIdeaRec(new Set(data.opportunities.map(o => o.id)));

  paintPager("pager", PAGE, data.total, PAGE_SIZE);

  // Restore open chat panels that were on this page before re-render.
  const list = document.getElementById("list");
  for (const id of Object.keys(CHATS)) {
    const log = list.querySelector(`[data-chatlog="${CSS.escape(id)}"]`);
    if (!log || !(CHATS[id] || []).length) continue;
    setChat(list, id, true);
    log.innerHTML = CHATS[id].map(turnHTML).join("");
  }

  if (API) { paintFeedback(); } else {
    document.querySelectorAll("[data-vote],[data-chat],[data-intro],[data-fbsend]")
      .forEach(b => { b.disabled = true; });
  }
}

// The calls list, the roster and the sources all page through this.
function paintPager(id, page, total, size) {
  const nav = document.getElementById(id);
  if (total <= size) {
    nav.hidden = true;
    nav.innerHTML = "";
    return;
  }
  nav.hidden = false;
  const pages = Math.ceil(total / size);
  const btns = [];
  btns.push(`<button type="button" data-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>Previous</button>`);
  btns.push(`<span class="pages">`);
  const window = 2;
  for (let p = 1; p <= pages; p++) {
    if (p === 1 || p === pages || (p >= page - window && p <= page + window)) {
      btns.push(`<button type="button" data-page="${p}" ${p === page ? 'aria-current="page"' : ""}>${p}</button>`);
    } else if (p === page - window - 1 || p === page + window + 1) {
      btns.push(`<span>…</span>`);
    }
  }
  btns.push(`</span>`);
  btns.push(`<button type="button" data-page="${page + 1}" ${page >= pages ? "disabled" : ""}>Next</button>`);
  nav.innerHTML = btns.join("");
}

document.getElementById("pager").addEventListener("click", e => {
  const b = e.target.closest("[data-page]");
  if (!b || b.disabled) return;
  const p = Number(b.dataset.page);
  if (!p || p === PAGE) return;
  PAGE = p;
  render();
  document.getElementById("list").scrollIntoView({ behavior: "smooth", block: "start" });
});

document.getElementById("advbtn").addEventListener("click", e => {
  const open = e.currentTarget.getAttribute("aria-expanded") !== "true";
  e.currentTarget.setAttribute("aria-expanded", String(open));
  document.getElementById("advbody").hidden = !open;
});

// One query per pause in typing, not per keystroke.
let QUERY_TIMER = null;
document.getElementById("q").addEventListener("input", e => {
  clearTimeout(QUERY_TIMER);
  QUERY_TIMER = setTimeout(() => {
    QUERY = e.target.value.trim();
    // A search is ranked by how well it matches, until the reader picks a
    // sort themselves; clearing the search goes back to the score.
    if (!SORT_CHOSEN) {
      SORT = QUERY ? "relevance" : "score";
      document.getElementById("sort").value = SORT;
    }
    PAGE = 1;
    render();
  }, 200);
});
document.getElementById("sort").addEventListener("change", e => {
  SORT = e.target.value; SORT_CHOSEN = true; PAGE = 1; render();
});
document.getElementById("area").addEventListener("change", e => {
  AREA = e.target.value; PAGE = 1; render();
});
document.getElementById("funder").addEventListener("change", e => {
  FUNDER = e.target.value; PAGE = 1; render();
});
// A bound on award size leaves out calls whose award is unknown, as the
// deadline range does with rolling calls.
function onAwardRange() {
  const lo = document.getElementById("award-min");
  const hi = document.getElementById("award-max");
  AW_MIN = lo.value; AW_MAX = hi.value;
  // Grey out the options that would make an empty range.
  for (const o of hi.options) o.disabled = !!(o.value && AW_MIN && +o.value < +AW_MIN);
  for (const o of lo.options) o.disabled = !!(o.value && AW_MAX && +o.value > +AW_MAX);
  PAGE = 1;
  render();
}
document.getElementById("award-min").addEventListener("change", onAwardRange);
document.getElementById("award-max").addEventListener("change", onAwardRange);
document.getElementById("fit").addEventListener("change", e => {
  MIN_FIT = e.target.value; PAGE = 1; render();
});
document.getElementById("posted").addEventListener("change", e => {
  POSTED_DAYS = e.target.value; PAGE = 1; render();
});
document.getElementById("match-kind").addEventListener("change", e => {
  M_KIND = e.target.value; PAGE = 1; render();
});
document.getElementById("match-status").addEventListener("change", e => {
  M_STATUS = e.target.value; PAGE = 1; render();
});
document.getElementById("staff-pick").addEventListener("change", e => {
  STAFF_F = e.target.value; PAGE = 1; render();
});
const staffName = v =>
  document.querySelector(`#staff-pick option[value="${CSS.escape(v)}"]`)?.dataset.name || v;
// A typed name filters only once it is one the datalist offers: half a name
// would otherwise empty the list on every keystroke. Clearing the box clears it.
function onParty(e) {
  const v = e.target.value.trim();
  const known = [...document.getElementById("party-list").options].some(o => o.value === v);
  const next = !v ? "" : known ? v : PARTY;
  if (next === PARTY) return;
  PARTY = next; PAGE = 1; render();
}
document.getElementById("party-pick").addEventListener("input", onParty);
document.getElementById("party-pick").addEventListener("change", onParty);
document.getElementById("clear-filters").addEventListener("click", clearFilters);
function syncDateBounds() {
  const from = document.getElementById("dl-from");
  const to = document.getElementById("dl-to");
  from.min = DL_MIN;
  to.max = DL_MAX;
  from.max = DL_TO || DL_MAX;
  to.min = DL_FROM || DL_MIN;
}
function onDeadlineRange() {
  DL_FROM = document.getElementById("dl-from").value;
  DL_TO = document.getElementById("dl-to").value;
  syncDateBounds();
  PAGE = 1;
  render();
}
["change", "input"].forEach(ev => {
  document.getElementById("dl-from").addEventListener(ev, onDeadlineRange);
  document.getElementById("dl-to").addEventListener(ev, onDeadlineRange);
});
// Clicking an area tag on a row filters to it, and keeps the picker in sync.
document.getElementById("list").addEventListener("click", e => {
  const tag = e.target.closest(".areatag");
  if (!tag) return;
  AREA = AREA === tag.dataset.area ? "" : tag.dataset.area;
  document.getElementById("area").value = AREA;
  PAGE = 1;
  render();
});
// Roster matches on or off for this viewer. Turning off also drops any roster
// filter in force: a filter whose control is hidden would narrow the list with
// no way to see why, or to undo it.
function paintRoster() {
  document.documentElement.classList.toggle("noroster", !ROSTER_ON);
  document.getElementById("roster-show").checked = ROSTER_ON;
}
function setRoster(on) {
  ROSTER_ON = on;
  try { localStorage.setItem(ROSTER_KEY, on ? "on" : "off"); } catch (e) {}
  if (!on) {
    for (const f of ["match", "via-me"]) {
      ACTIVE.delete(f);
      document.querySelector(`.chip[data-filter="${f}"]`)?.setAttribute("aria-pressed", "false");
    }
    AREA = M_KIND = M_STATUS = STAFF_F = PARTY = "";
    for (const id of ["area", "match-kind", "match-status", "staff-pick", "party-pick"]) {
      document.getElementById(id).value = "";
    }
  }
  paintRoster();
  PAGE = 1;
  render();
}
paintRoster();
document.getElementById("roster-show").addEventListener("change", e => setRoster(e.target.checked));

// Delegated: the Call type chips are painted from the profile after load.
document.addEventListener("click", e => {
  const btn = e.target.closest(".chip[data-filter]");
  if (!btn) return;
  const f = btn.dataset.filter;
  ACTIVE.has(f) ? ACTIVE.delete(f) : ACTIVE.add(f);
  btn.setAttribute("aria-pressed", ACTIVE.has(f));
  PAGE = 1;
  render();
});
