"""
Static site generator. Reads data/, writes site/_out/. Never fetches.

`./serve.sh` builds and serves at 127.0.0.1:8788. .github/workflows/deploy.yml publishes
site/_out to Cloudflare Pages after checks pass on main.

Every figure rendered comes from a file under data/, which is derived from bytes under
archive/, which carry the fetch that produced them. If a number cannot be traced back
that far it does not belong on a page.

Where a value is absent at source it renders as "..." — the nil-mark from Union Budget
Statements 4A/4B — and never as a blank or a zero. Absence is the subject here, so it
gets a notation rather than a gap.
"""

import argparse
import collections
import functools
import glob
import hashlib
import html
import json
import re
import os
import shutil
import urllib.parse
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(HERE, "_out")

# Set this when the site gets a home. Used only for sitemap and canonical URLs.
# The host this register is actually served from. It was schemes.pages.dev, which is not
# this site: every one of the 23,958 URLs in sitemap.xml, the Sitemap line in robots.txt
# and the url column of schemes.csv pointed at a domain that does not serve this register.
# A sitemap is an instruction to a crawler and that one sent it somewhere else entirely.
SITE_BASE = os.environ.get("SITE_BASE", "https://india-schemes.pages.dev").rstrip("/")

ISSUE_URL = "https://github.com/urbanmorph/schemes/issues/new"
# Who read the labels every precision here is counted against. They were written in the
# sessions that built each classifier, by Claude, and long described as "hand labels",
# which a reader takes to mean a person. No person has checked them.
LABELLED_BY = ("The labels were read by Claude, an AI model, not by a person, and no person "
               "has checked them.")

# display=optional, not swap. With swap the browser paints in the fallback and then
# re-lays-out the page when each webfont arrives, and a trace named exactly that as the
# cause of a 0.32 layout shift: Spectral and IBM Plex Mono landing at 1.7s moved the pill
# group, the ministry input and the state select under a reader's cursor. optional gives
# the fonts a short window to arrive and otherwise keeps the fallback for that page view,
# so the layout is decided once and never moves.
#
# The cost is real and is the right way round: a first-time visitor on a slow connection
# reads the register in a system font, and sees the intended one on their next page,
# because by then it is cached. Nobody has the page rearrange itself while they read.
FONTS = ("https://fonts.googleapis.com/css2?family=Spectral:ital,wght@0,400;0,500;0,600;1,400"
         "&family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Mono:wght@400;500"
         "&display=optional")

# "/" is the scheme list and nothing else. It held the findings above the list for a
# while, on the argument that a reader should be able to check a claim against the rows
# without leaving the page. Most readers come to find a scheme, and they had to scroll
# past six findings to reach the search box. The findings have their own page, and every
# finding there links back to the rows that support it.
ROUTES = [("/", "index.html"), ("/findings", "findings.html"), ("/states", "states.html"),
          ("/divergence", "divergence.html"),
          ("/audit", "audit.html"), ("/changes", "changes.html")]


def link(file):
    """The URL for a built file. Files keep their .html; links drop it.

    Cloudflare Pages serves foo.html at /foo and 308-redirects /foo.html to it, so every
    link written with the extension costs a redirect and every URL published in the CSV
    is a hop away from the page it names. A think tank citing a row should get the page,
    not a redirect to it. site/serve.py resolves extensionless paths the same way, so the
    local preview and the deployed site agree rather than diverging.
    """
    return file[:-5] if file.endswith(".html") else file


def e(s):
    return html.escape(str(s if s is not None else ""), quote=True)


# Stopwords for the search keyword extract. Kept deliberately blunt: the aim is to drop
# words that appear in almost every scheme description, not to do linguistics.
_KW_STOP = set("""a an the of for and or to in on at by with from as is are was were be
been being this that these those it its their they them he she his her which who whom
whose what when where why how all any both each few more most other some such no nor not
only own same so than too very can will just should now under over between into during
scheme schemes yojana yojna government state central india indian department ministry
provided provide provides shall may must also been being will benefit benefits
beneficiary beneficiaries applicant applicants eligible eligibility assistance amount
rs per year years annum through under given give given""".split())


def keywords(text, name, limit=8):
    """Distinctive words from a description, for search.

    The full description would be the better index and costs far too much: 242 characters
    on 4,767 rows is about 170 KB gzipped on a page that is already heavy. Words already
    in the scheme name are dropped too, since the name is indexed separately.

    Eight is where the curve flattens. Measured on the built page, against a baseline of
    346 KB with no description indexed at all:

        limit  6  ->  418 KB   "widow" finds 100
        limit  8  ->  444 KB   "widow" finds 109
        limit 10  ->  468 KB   "widow" finds 125
        limit 14  ->  516 KB   "widow" finds 134

    Eight buys 81% of the coverage for 58% of the weight.
    """
    have = set(re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split())
    out, seen = [], set()
    for w in re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split():
        if len(w) < 4 or w in _KW_STOP or w in have or w in seen or w.isdigit():
            continue
        seen.add(w)
        out.append(w)
        if len(out) >= limit:
            break
    return out


def md(src, limit=None):
    """A deliberately small markdown subset: paragraphs, lists, bold, italic, links.

    Escaped before any formatting is applied, because this text comes from an external
    API and is rendered verbatim on 4,700 pages. Only http and https links are emitted.
    """
    if not src:
        return ""
    t = src if limit is None else src[:limit]
    # The source mixes markdown with stray HTML line breaks; escaping first would render
    # them as visible "<br>" text on the page.
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    # Source text is reproduced as published, except for dash punctuation: 35 of the
    # 4,771 descriptions use an em-dash and the house rule is that none reach the page.
    # An en-dash rather than a comma, because where the author reached for a dash a dash
    # is what the sentence wants; swapping in a comma rewrites their punctuation instead
    # of restyling it. Declared on the page rather than done silently.
    t = re.sub(r"\u2014", "\u2013", t)
    # The source is ALREADY html-escaped by myScheme: its text carries "&amp;" where the
    # scheme name has an ampersand. Escaping that again produced "&amp;amp;", which renders
    # on the page as a literal "&amp;" in the middle of a sentence. Decoding first and then
    # escaping is still safe, and is the only way to get one level of encoding out of text
    # that arrives with an unknown number of them: "&lt;script&gt;" decodes to "<script>"
    # and re-escapes to exactly what it started as.
    # Until it stops changing, because the source arrives with a VARYING number of encodings
    # and one pass only removes one. This is worse than it sounds: myScheme's eligibility
    # text for nsakppy is double-encoded, and mdiis needs FORTY-FIVE rounds to settle: a
    # single ampersand in "Computer Science & Engineering" reaches this register as a
    # 476-character run of &amp;amp;amp;, and that one field shrinks from 1,812 characters
    # to 1,336 once unwound. Their data has evidently been round-tripped through an escaping
    # layer dozens of times, each pass recorded as content.
    #
    # Bounded at 64, comfortably above the 45 measured across all 4,771 records, so a
    # pathological input cannot spin. A field that hit the bound would stop and render
    # escaped rather than loop, which is the safe way to fail.
    for _ in range(64):
        u = html.unescape(t)
        if u == t:
            break
        t = u
    t = e(t)
    t = re.sub(r"&amp;quot;", "&quot;", t)
    t = re.sub(r"\[([^\]]{1,120})\]\((https?://[^\s)]{1,300})\)",
               r'<a href="\2" target="_blank" rel="noopener">\1</a>', t)
    t = re.sub(r"\*\*([^*]{1,300})\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?<![*\w])\*([^*\n]{1,300})\*(?![*\w])", r"<i>\1</i>", t)

    html_out, bullets = [], []

    def flush():
        if bullets:
            html_out.append("<ul>" + "".join(f"<li>{b}</li>" for b in bullets) + "</ul>")
            bullets.clear()

    for raw in t.split("\n"):
        line = raw.strip()
        if not line:
            flush()
            continue
        m = re.match(r"^(?:[-*\u2022]|\d+\.)\s+(.*)$", line)
        if m:
            bullets.append(m.group(1))
        else:
            flush()
            html_out.append(f"<p>{line}</p>")
    flush()
    return "".join(html_out)


def inr(x):
    """Indian digit grouping: last three, then pairs. 1864350 -> 18,64,350.

    A register of Indian government spending should write rupee figures the way the
    Budget documents it draws from write them. It also stops the number reformatting
    when the browser recomputes it, since the client already uses en-IN.
    """
    try:
        n = int(round(float(x)))
    except (TypeError, ValueError):
        return None
    sign = "-" if n < 0 else ""
    d = str(abs(n))
    if len(d) <= 3:
        return sign + d
    head, tail = d[:-3], d[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return sign + ",".join(parts) + "," + tail


def num(x):
    return f"{x:,}" if isinstance(x, (int, float)) else '<span class="nil">...</span>'


_LOADED = {}


def load(rel, default=None):
    """A data file, parsed once per build. registry.json was read four times, checks.json
    (19 MB) twice and each state's classification.json four times. Callers treat the result
    as read-only; one that must change it copies first."""
    p = os.path.join(ROOT, rel)
    if p not in _LOADED:
        if not os.path.exists(p):
            return default
        with open(p, encoding="utf-8") as fh:
            _LOADED[p] = json.load(fh)
    return _LOADED[p]


# --------------------------------------------------------------------- chrome

# Words that already tell a searcher a name is a scheme, so the title need not add one.
# Devanagari has no \b: its vowel signs are not word characters, so those match bare.
KIND = re.compile(r"\b(scheme|yojana|yojna|mission|programme|program|abhiyan|nidhi|fund)\b"
                  r"|योजना|मिशन|कार्यक्रम",
                  re.I)                       # yojana, mission, karyakram


def place_of(entry):
    """The one government a scheme belongs to, or None. Only what the record states: a
    Union Budget line is central by definition, and anything else unplaced stays so."""
    st = entry.get("state")
    named = [x for x in (st if isinstance(st, list) else [st] if st else []) if x and x != "All"]
    srcs = set(entry.get("sources") or [])
    if entry.get("level_value") == "central" or (not named and srcs and srcs <= {"budget", "outcome"}):
        return "Government of India"
    return named[0] if len(named) == 1 else None


def seo_title(name, short, entry):
    """A scheme page's <title>: the name, then where it applies.

    The page heading stays the scheme's own short title, which is often an acronym like
    ANIDAS. Nobody searches "ANIDAS" alone, and a title of only that cannot say whose
    scheme it is. The place is what a searcher adds, so it goes in the title, and so does
    the word "scheme" unless the name already carries one.
    """
    if (entry or {}).get("classified") == "budget head":
        # "Actual Recoveries (CS)" is an accounting line, not a scheme, and twelve of them
        # in twelve demands were each titled a Government of India scheme. The demand is
        # what tells them apart.
        demand = (((entry.get("detail") or {}).get("budget")) or {}).get("demand_no")
        return f"{name}: Union Budget line" + (f", Demand No. {demand}" if demand else "")
    place = place_of(entry)
    if place and place.lower() in name.lower().replace("&", "and"):
        place = None                          # already in the name; once is enough
    base = name
    # A name with a bracket already carries its acronym, and myScheme's short title for it
    # is then usually that acronym run together with the rest of the name.
    if (short and "(" not in name and short.lower() not in name.lower()
            and len(name) + len(short) + 3 <= 70):
        base = f"{name} ({short})"
    if KIND.search(name):
        return f"{base}, {place}" if place else base
    return f"{base}: {place or 'government'} scheme"


def ld_script(obj):
    """schema.org structured data as a <script> block. "<" is escaped so that no value,
    however it was written at source, can close the tag and spill into the page."""
    return ('<script type="application/ld+json">'
            + json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
            + "</script>")


def shell(title, active, body, depth=0, desc="", canon="", ld=None):
    # Descriptions are built from source text that has not been through md(), so the
    # dash rule has to be applied here too or the build guard catches it later.
    desc = re.sub(r"\u2014", "\u2013", desc or "")
    up = "../" * depth
    st = shell.status or {}
    verdict = st.get("verdict")
    if verdict == "COMPLETE":
        dot, verdict_word = "", "COMPLETE"
    elif verdict:
        dot, verdict_word = " bad", verdict
    else:
        dot, verdict_word = " warn", "no run yet"

    # The collection's own finish time where the snapshot records it, falling back to the
    # verify time for snapshots archived before that field existed.
    days = "..."
    stamp = st.get("collection_finished") or st.get("last_complete_run")
    if stamp:
        try:
            t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            d = (datetime.now(timezone.utc) - t).days
            days = "today" if d == 0 else f"{d} day{'s' if d != 1 else ''} ago"
        except Exception:
            pass

    # `href="{up}"` produced an empty href at depth 0, which resolves to the current
    # document — so "/" in the nav silently reloaded whatever page you were already on
    # instead of going home. `up or "./"` gives "./" at the root and "../" one level down.
    home = up or "./"
    nav = "".join(
        f'<a class="route{" on" if r == active else ""}" '
        f'href="{home if f == "index.html" else up + link(f)}">{e(r)}</a>'
        for r, f in ROUTES)

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)} &middot; The Schemes Register</title>
<meta name="description" content="{e(desc[:158])}">
<meta property="og:title" content="{e(title)} &middot; The Schemes Register">
<meta property="og:description" content="{e(desc[:158])}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="The Schemes Register">
<meta property="og:image" content="{SITE_BASE}/og.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="The Schemes Register: every scheme any government source names, and what each one fails to say">
<meta name="twitter:card" content="summary_large_image">
{f'<link rel="canonical" href="{e(canon)}">' if canon else ""}
{f'<meta property="og:url" content="{e(canon)}">' if canon else ""}
{ld_script(ld) if ld else ""}
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{FONTS}">
<link rel="stylesheet" href="{up}theme.css?v={CSS_V}">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Ccircle cx='6' cy='21' r='3.4' fill='%23C26E0D'/%3E%3Ccircle cx='16' cy='21' r='3.4' fill='%23C26E0D'/%3E%3Ccircle cx='26' cy='21' r='3.4' fill='%23C26E0D'/%3E%3C/svg%3E">
</head><body>
<a class="skip" href="#main">Skip to the register</a>
<header class="mast"><div class="wrap mast-in">
  <a class="brand" href="{home}">
    <span class="nil" aria-hidden="true">...</span>
    <span><span class="brandname">The Schemes Register</span>
    <span class="sub">Indian government scheme data &middot; and what is missing from it</span></span>
  </a>
  <nav class="routes" aria-label="Sections">{nav}</nav>
  <button class="tbtn" id="themeBtn" type="button">&#9686; theme</button>
</div></header>
<div class="fresh"><div class="wrap">
  <span class="dot{dot}"></span>
  <span>Last complete collection <b>{days}</b></span>
  <span class="sep">&middot;</span><span>snapshot <b>{e(st.get('snapshot') or '...')}</b></span>
  <span class="sep">&middot;</span>
  <span>{num(st.get('records_parsed'))} of {num(st.get('expected_total'))} records
        &middot; {num(st.get('pages_written'))}/{num(st.get('pages_expected'))} pages</span>
  <span class="sep">&middot;</span><span>verdict <b>{e(verdict_word)}</b></span>
  <span class="sep">&middot;</span><span>{num(st.get('snapshots'))} snapshot(s) held</span>
</div></div>
<main id="main" tabindex="-1"><div class="wrap">{body}</div></main>
<footer><div class="wrap">
  <div class="srcs">
    <b>Every figure on this page comes from one of these government sources</b>
    <a href="https://www.myscheme.gov.in/" target="_blank" rel="noopener">myScheme</a>
    <span>scheme records, eligibility, benefits</span>
    <a href="https://www.indiabudget.gov.in/doc/eb/stat4a.pdf" target="_blank" rel="noopener">Union Budget, Statements 4A and 4B</a>
    <span>per-scheme allocations</span>
    <a href="https://www.indiabudget.gov.in/" target="_blank" rel="noopener">Outcome Budget, Output Outcome Monitoring Framework</a>
    <span>output and outcome targets</span>
    <a href="https://dbtbharat.gov.in/" target="_blank" rel="noopener">DBT Bharat</a>
    <span>direct benefit transfer listings</span>
    <a href="{up}states">State budget books</a>
    <span>{word(len(STATE_OF)).lower()} states&rsquo; own scheme lines</span>
    <a href="https://cag.gov.in/en/audit-report" target="_blank" rel="noopener">CAG audit reports</a>
    <span>which schemes were audited, and how each was set up</span>
    <p>Collected {e(st.get('snapshot') or '')}. The archive keeps every answer byte for
    byte, so you can trace any figure here to the request that produced it. This site
    calculates nothing from a source that is not named above.</p>
  </div>
  <div class="foot">
    <span>The Schemes Register</span>
    <span><a href="{ISSUE_URL}?template=missing-figure.yml" target="_blank" rel="noopener">Report a wrong or missing figure</a>
      &middot; code MIT, data CC BY 4.0</span>
  </div>
</div></footer>
<script>
document.getElementById('themeBtn').addEventListener('click',function(){{
  var r=document.documentElement,c=r.getAttribute('data-theme');
  if(!c)c=(window.matchMedia&&window.matchMedia('(prefers-color-scheme: dark)').matches)?'dark':'light';
  r.setAttribute('data-theme',c==='dark'?'light':'dark');
}});
</script>
</body></html>"""


shell.status = {}


# Content hash in the stylesheet URL. Without it a browser happily pairs freshly built
# HTML with a cached stylesheet, which is not a cosmetic problem: the hero markup and
# the hero CSS changed together, and the old grid applied to the new markup laid the
# title and standfirst out as two columns. Versioning the URL makes that pairing
# impossible instead of relying on anyone remembering to hard-refresh.
def _css_version():
    try:
        with open(os.path.join(HERE, "theme.css"), "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()[:8]
    except OSError:
        return "0"


CSS_V = _css_version()


# --------------------------------------------------------------------- pages

# How many rows ship as HTML. Enough to fill a screen and to give a crawler and a no-JS
# reader a real table; the rest arrive as data and are rendered in windows.
SEED_ROWS = 60
# How many rows the browser renders at once, and how many it appends when the reader
# reaches the end of them.
WINDOW = 300


def state_of_schemes(entries):
    """The register's standing verdict, in the order the evidence narrows.

    The overview used to open with five source counts and a search box, which tells a
    reader how much this register HOLDS and nothing about what it FOUND. Everything the
    project has established lived one click away on /divergence and /state, and a reader
    who never clicked left with the impression of a catalogue.

    It is a funnel because that is the actual shape of the finding: every number here is a
    subset of the one above it, and the drop between two rows is the claim. Reading them as
    separate statistics loses the argument that connects them.

    IT TAKES `entries`, THE SAME LIST THE TABLE BELOW RENDERS, AND THAT IS THE WHOLE POINT.
    The first version of this block opened with 5,478 and called it "the most generous
    count", which is the union of the four NATIONAL sources. The table three inches below
    it said 10,598. Both numbers were right and they count different things: the extra
    5,120 are rows from fifteen state budget books that clear that state's listing bar and
    match no myScheme record, schemes that exist only in a state's own accounts. Publishing
    one of them as the total, on the homepage, is precisely the failure this register was
    built to document in others. Counting the rendered list rather than a file that happens
    to hold a similar number is what stops it happening again.

    Every figure is computed at build time and none is typed here, for the reason the
    /divergence warnbox already gives about its own: a number written into prose drifts from
    the number in the file, and this one is the first thing a reader sees.
    """
    reg = load("data/registry.json", {}) or {}
    leg = load("data/legibility.json", {}) or {}
    cagd = load("data/cag/audited.json", {}) or {}
    ck = (load("data/checks.json", {}) or {}).get("summary", {}).get("by_check", {})

    # `held` is the rendered list. `national` is the four-source union inside it, and the
    # remainder is what only a state's own book names.
    held = len(entries)
    national = reg.get("national_entries") or 0
    cag_only = reg.get("cag_only_entries") or 0
    state_only = max(0, held - national - cag_only)
    one = int((reg.get("in_n_sources") or {}).get("1") or 0)

    absent = 0
    absent_lakh = 0.0
    states_classified = 0
    for f in sorted(glob.glob(os.path.join(ROOT, "data", "*", "classification.json"))):
        with open(f, encoding="utf-8") as fh:
            d = json.load(fh)
        rows = d.get("absent_distinct") or []
        states_classified += 1
        absent += len(rows)
        absent_lakh += sum((r.get("be_lakh") or 0) for r in rows)

    surveyed = leg.get("states_surveyed") or 0
    refused = leg.get("states_refused") or 0
    # What the two national sources say is behind the refusals. Neither is this register's,
    # and that is the point: for these states it has no number of its own to offer.
    ref = [r for r in (leg.get("states") or []) if not r.get("built")]
    ref_dbt = sum(r.get("dbt_state_schemes") or 0 for r in ref)
    ref_ms = sum(r.get("myscheme_records") or 0 for r in ref)

    # The documentation check that fails most often, chosen by measurement rather than by
    # which one makes the better sentence.
    worst = max(ck.items(), key=lambda kv: kv[1].get("fail_pct", 0)) if ck else None
    worst_label = {
        "end_date_recorded": "carry no end date",
        "start_date_recorded": "carry no start date",
        "implementing_agency_named": "name no implementing agency",
        "application_path_published": "publish no way to apply",
        "benefit_quantified": "do not say what the benefit is worth",
    }.get(worst[0] if worst else "", "fail this register's weakest documentation test")

    audited = cagd.get("joins_published") or 0
    audit_of = cagd.get("register_names") or held

    steps = [
        (num(held), "schemes this register can name",
         f"At least one of the four national sources names {num(national)} of them, and "
         f"{num(cag_only)} are named only in CAG audit reports, many of them ended. The other "
         f"{num(state_only)} are in no national list. They are lines in a state&rsquo;s own "
         f"budget book that the state files as schemes. Even this total is a floor. The union "
         f"merges too little on purpose, and a machine cannot read {word(refused).lower()} "
         f"states&rsquo; budgets at all.", "/#schemes", "Search all of them"),
        (f"{one / national:.0%}" if national else "&hellip;",
         f"of the {num(national)} that reach a national source are named by only one of them",
         f"{num(one)} appear in one government list and in no other. One country has four "
         f"sources and no agreed register of what it runs. This number measures that gap.",
         "/divergence",
         "See the four sources disagree"),
        (num(absent), "are funded by a state budget and listed by no national portal",
         f"Across the {num(states_classified)} states this register reads closely, worth "
         f"&#8377;{inr(round(absent_lakh / 100))} crore of provision in the current cycle. "
         f"Each one has its name, its score and the label that judged it.",
         "/states", "See them state by state"),
        (f"{refused} of {surveyed}", "states publish a budget no machine can read",
         f"DBT Bharat counts {num(ref_dbt)} state schemes between those {word(refused).lower()} and "
         f"myScheme lists {num(ref_ms)}. They are the only sources for these states, and they "
         f"disagree about every one. The budget that would settle it is the document a machine "
         f"cannot read. This register accuses no state of hiding anything. The cause is how a "
         f"file was saved, and each state&rsquo;s entry names the one change that would fix "
         f"it.", "/states", "Read each refusal"),
        (f"{worst[1].get('fail_pct', 0):.0f}%" if worst else "&hellip;",
         f"of the portal&rsquo;s own records {worst_label}",
         "myScheme is the only source here written for citizens. The others are written for "
         "accountants. This is the field myScheme most often leaves blank. Every scheme page "
         "on this site shows which tests its record passes.", "/#schemes", "Search the records"),
        (f"{audited} of {num(audit_of)}", "scheme names reach a CAG audit report",
         f"The catalogue holds {num(cagd.get('reports_in_catalogue') or 0)} reports. Of the "
         f"names above, {num(cagd.get('register_names_national') or 0)} come from the national "
         f"sources and {num(cagd.get('register_names_state') or 0)} from state budget books."
         f" A name in two sources counts once here, so this number "
         f"is smaller than the {num(held)} rows. This register records that an audit exists, "
         f"its subject and where to read it. It never records what an audit concluded. Only "
         f"the CAG publishes that.", "/audit", "See the catalogue"),
    ]

    rows = "".join(
        f'<div class="sos-row">'
        f'<div class="sos-n">{v}</div>'
        f'<div class="sos-b"><div class="sos-lbl">{lbl}</div>'
        f'<p class="sos-why">{why}</p></div>'
        f'<a class="sos-go" href="{href}">{cta} &rarr;</a>'
        f'</div>'
        for v, lbl, why, href, cta in steps)

    return f'''
<section class="sos" id="state-of-the-schemes">
  <div class="sos-hd">
    <div class="eyebrow">The state of the schemes</div>
    <div class="sos-date">Rebuilt {e(str(leg.get("built_at") or "")[:10])}</div>
  </div>
  <p class="standfirst">What this register has found, from the widest count to the
  narrowest. The build counts every number from the archived sources and counts it again
  every month.</p>
  {rows}
</section>
'''


def page_index(entries):
    """The front page: find a scheme. The findings are on /findings."""
    return f"""
<div class="topline">
  <div>
    <div class="eyebrow">Find a scheme</div>
    <h1 class="pagetitle">Every scheme any government source names, in one list</h1>
  </div>
  <a class="jump" href="/findings">What the register has found &rarr;</a>
</div>

{index_section(entries)}
"""


def page_findings(census, checks, dbt, entries):
    facets = (census or {}).get("facets", {})
    lvl = facets.get("level", {})
    summ = (checks or {}).get("summary", {})
    by = summ.get("by_check", {})

    dbt_total = (dbt or {}).get("state_total")
    ms_state = lvl.get("State")

    cells = [
        ("myScheme total", num((census or {}).get("total")), "api/search/v6"),
        ("Central", num(lvl.get("Central")), "level facet"),
        ("State", num(ms_state), "level facet"),
        ("DBT state schemes", num(dbt_total), "36 dashboards"),
        ("Outcome framework", num(sum(1 for en in (entries or []) if "outcome" in en.get("sources", ()))),
         "schemes with targets"),
    ]
    strip = "".join(f'<div class="cell"><div class="k">{e(k)}</div>'
                    f'<div class="v">{v}</div><div class="n">{e(n)}</div></div>'
                    for k, v, n in cells)

    kar_ms = myscheme_state_counts(entries, census).get("Karnataka")
    kar_dbt = (dbt or {}).get("states", {}).get("Karnataka")

    qrows = ""
    for k, label in [("implementing_agency_named", "Implementing agency named"),
                     ("end_date_recorded", "End date recorded"),
                     ("stored_urls_well_formed", "Stored URLs well-formed"),
                     ("eligibility_documented", "Eligibility documented"),
                     ("benefit_quantified", "Benefit quantified")]:
        v = by.get(k)
        if not v:
            continue
        qrows += (f'<tr><td>{e(label)}</td><td class="num">{num(v["fail"])}</td>'
                  f'<td class="num gap">{v["fail_pct"]}%</td></tr>')

    return f"""
<div class="topline">
  <div>
    <div class="eyebrow">Findings</div>
    <h1 class="pagetitle">What the government&rsquo;s scheme data leaves out</h1>
  </div>
  <a class="jump" href="#argument">Why this register exists &darr;</a>
</div>

{state_of_schemes(entries)}

<section class="hero" id="argument">
  <div class="bignil" aria-hidden="true">...</div>
  <div class="eyebrow">The argument</div>
  <h2>Karnataka runs {num(kar_ms)} welfare schemes. Or {num(kar_dbt)}. It depends which government portal you <em>ask</em>.</h2>
  <p class="standfirst muted">Three central government sources publish counts of India's
  welfare schemes. None of them agree, none reconciles to the others, and none keeps a
  record of what it said last month. This register keeps that record, and publishes
  what is missing as carefully as what is there.</p>
</section>

<div class="census">{strip}</div>

<section class="sec">
  <h2>What this is</h2>
  <div class="sec-note">And what it does not do</div>
  <div class="measure">
    <p>To apply for a scheme, use myScheme. This register records <em>the data about</em>
    schemes. It shows how completely each source documents a scheme, where the sources
    contradict one another, and what changed since last month.</p>
    <p>Every claim here is about how the government publishes. None is about whether a
    scheme works. &ldquo;No end date recorded&rdquo; describes a database field, and says
    nothing about the scheme itself.</p>
  </div>
</section>

<section class="sec">
  <h2>What the records are missing</h2>
  <div class="sec-note">Tier-1 checks &middot; deterministic, no network, no false positives
    &middot; {num(summ.get('schemes'))} schemes</div>
  <div class="tscroll"><table>
    <thead><tr><th>Check</th><th class="num">Schemes failing</th><th class="num">Share</th></tr></thead>
    <tbody>{qrows or '<tr><td colspan="3" class="muted">run parse/checks.py</td></tr>'}</tbody>
  </table></div>
  <div class="sec-note" style="margin-top:9px">This table leaves out link checks and
    cross-source joins on purpose. Both have real error bars and need a methodology page.
    The checks above have none.</div>
</section>
"""


# How a state's refusal is grouped for the callout. The point of grouping is that "eight
# states cannot be read" is one fact and eight separate excuses; "three of them draw their
# names instead of writing them" is a pattern, and a pattern is what a reader can act on.
REFUSAL_GROUP = {
    "list": ("serves", "serve", "no scheme list at all",
             "Assam publishes none for this cycle. Himachal Pradesh publishes thirty "
             "documents and serves none of them"),
    "text": ("publishes", "publish", "names as pictures rather than as text",
             "Bihar converts each page to vector curves before it publishes the book"),
    "bounded": ("publishes", "publish", "names a machine cannot find the end of",
                "Gujarat runs the name, the code and the target into one column. "
                "Rajasthan breaks names across lines mid-word"),
    "english": ("publishes", "publish", "no English at all",
                "a machine can read the names but cannot join them to a list in English"),
}


NIL = '<span class="nil">&middot;&middot;&middot;</span>'

# Small counts read better as words in a headline, and a headline that hardcodes them goes
# stale the first time a state moves. This one already did: Uttar Pradesh moved from the
# refusals to the built states and the heading still said fourteen and eight.
WORDS = {0: "No", 1: "One", 2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six",
         7: "Seven", 8: "Eight", 9: "Nine", 10: "Ten", 11: "Eleven", 12: "Twelve",
         13: "Thirteen", 14: "Fourteen", 15: "Fifteen", 16: "Sixteen", 17: "Seventeen",
         18: "Eighteen", 19: "Nineteen", 20: "Twenty"}


def word(n):
    return WORDS.get(n, f"{n:,}")


def legibility_section(leg, ms=None):
    """The state scoreboard, and the eight refusals named on the same page as the wins.

    This page could name Karnataka's hidden schemes and could not name Gujarat's, and it
    used to report the first and say nothing about the second. Silence there reads as
    "nothing to find in Gujarat", when Gujarat publishes a great deal and publishes it in a
    shape no machine can read. So the refusals are on the page, and they are not a
    footnote: they get the same columns as the states that yielded.

    The five tests are SEQUENTIAL, and the display has to carry that or it lies. A state
    that fails the second test was never given the third, so its third cell is the nil-mark
    this register already uses for absent-at-source, never a cross. Bihar draws its scheme
    names as curves; nobody knows whether those names are bounded, and printing three
    crosses under Bihar would be manufacturing two extra failures out of one real one.
    """
    if not leg or not leg.get("states"):
        return ""
    tests = leg["tests"]
    built = [r for r in leg["states"] if r["built"]]
    refused = [r for r in leg["states"] if not r["built"]]

    def cells(r):
        out = ""
        for t in tests:
            v = r["tests"].get(t["key"])
            out += ('<td class="t">' + (
                '<span class="mark p">&#10003;</span>' if v is True else
                '<span class="mark f">&#10007;</span>' if v is False else
                '<span class="nil" title="never reached: an earlier test decided this '
                'state">&middot;&middot;&middot;</span>') + "</td>")
        return out

    def row(r):
        # The scheme count is the state's own claim about itself and belongs beside its
        # score: a state that clears five tests and names 134 schemes and one that clears
        # five and names 9,024 are not the same result.
        m = r.get("measured") or {}
        n = m.get("rows")
        named = num(n) if n else NIL
        # A state that is read and not yet on the site says so in the cell that would
        # otherwise imply a reader can go and look at those schemes.
        if n and not m.get("absence_claims_published"):
            named += '<span class="of" title="listed from the state\'s own budget book; '\
                     'no classifier yet, so no row here is named as hidden">'\
                     '<br>listed, not yet judged</span>'
        # EVERY built state's name links to its register page. The link used to be there
        # only for states without a classifier, which orphaned all fifteen pages the moment
        # the last classifier landed: a classifier decides which lines this register calls
        # schemes and does not make the rest of a state's book stop existing.
        label = e(r["state"])
        if r["built"] and r.get("key"):
            label = f'<a href="{link("state/" + r["key"] + ".html")}">{label}</a>'
        return (f'<tr class="{"" if r["built"] else "refused"}">'
                f'<td>{label}</td>{cells(r)}'
                f'<td class="num">{r["cleared"]}<span class="of"> of '
                f'{r["tests_run"]}</span></td>'
                f'<td class="num">{named}</td>'
                f'<td class="muted lg-why">{e(r["why"])}</td></tr>')

    # Ordered by what the reader is being told: the states that yielded, best first and
    # largest first within a score, then the states that did not, in the order they gave up.
    order = {t["key"]: i for i, t in enumerate(tests)}
    built.sort(key=lambda r: (-r["cleared"], -((r.get("measured") or {}).get("rows") or 0)))
    refused.sort(key=lambda r: (-order.get(r["failed_at"], 9), r["state"]))

    heads = "".join(f'<th class="t" title="{e(t["what"])}">{e(t["label"])}</th>' for t in tests)
    named = num(leg.get("schemes_named"))

    groups = ""
    for key, _, _ in [(t["key"], 0, 0) for t in tests]:
        hit = [r for r in refused if r["failed_at"] == key]
        if not hit or key not in REFUSAL_GROUP:
            continue
        vs, vp, what, detail = REFUSAL_GROUP[key]
        names = [r["state"] for r in hit]
        names = ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]
        groups += (f'<li><b>{e(names)}</b> {vs if len(hit) == 1 else vp} {what}. '
                   f'{detail[0].upper() + detail[1:]}.</li>')

    # What the national sources say is behind the refusals, so the scoreboard names a
    # size and not only a count of states.
    leg_dbt = sum(r.get("dbt_state_schemes") or 0
                  for r in (leg.get("states") or []) if not r.get("built"))
    return f"""
<section class="sec" id="legibility">
  <h2>{word(leg.get("states_built"))} states can be read by a machine.
    {word(leg.get("states_refused"))} cannot, and that is a finding about those
    {word(leg.get("states_refused")).lower()}.</h2>
  <div class="sec-note">{num(leg.get("states_surveyed"))} states surveyed against their own
    budget documents &middot; five tests each &middot; {named} schemes named in the
    {num(leg.get("states_built"))} that yield &middot; DBT Bharat counts {num(leg_dbt)} more
    behind the {num(leg.get("states_refused"))} that do not</div>
  <p class="standfirst">Every number further down this page comes from a state whose budget
  a machine could read. That is not the same as a state that publishes one. Gujarat
  publishes more than most states here and cannot be read at all; Bihar publishes more than
  Gujarat and converts it to drawings first. When a machine cannot read a state&rsquo;s
  budget, that is a fact about the state. This page shows those states beside the ones a
  machine can read.</p>
  <p><a class="jump" href="/states#refused">What stops each of the
  {num(leg.get("states_refused"))}, and what would undo it &rarr;</a></p>

  <div class="tscroll"><table id="legib" aria-label="Every state surveyed, against five tests">
    <thead><tr><th>State</th>{heads}<th class="num">Cleared</th>
      <th class="num">Schemes named</th><th>What decides it</th></tr></thead>
    <tbody>{"".join(row(r) for r in built)}
      <tr class="lg-sep"><td colspan="{len(tests) + 4}">Surveyed, and does not yield a
        machine-readable scheme list</td></tr>
      {"".join(row(r) for r in refused)}</tbody>
  </table></div>

  <div class="warnbox">
    <b>What the {word(leg.get("states_refused")).lower()} refusals have in common, which is
      less than it looks</b>
    <ul class="lg-list">{groups}</ul>
    <p style="margin:8px 0 0">Only one of the {word(leg.get("states_refused")).lower()} is a
    layout problem. Each of the others comes from a decision. One state sets its budget in
    a legacy font. One converts it to curves before it publishes it. One lists an English
    edition and serves a 404 for it. One publishes nothing for the current cycle. Only the
    state can reverse each decision.</p>
  </div>

  <div class="warnbox">
    <b>What this register counts as a scheme, in one sentence, because it used to count two
      things</b>
    A scheme is a line where <b style="display:inline;color:var(--ink);font-family:inherit;
    font-size:inherit;text-transform:none;letter-spacing:0">the money buys an identifiable
    benefit received by a person or household</b>: cash, a kit, food, a scholarship, a
    stipend, a fee waiver, a pension, insurance, a subsidy that lowers what that household
    pays, a loan or an interest subvention on its own borrowing, free travel, free power, a
    house, a named treatment entitlement, or training in which the trainee is himself the
    beneficiary class. It is <em>not</em> a scheme where the money runs, builds, staffs or
    maintains an organisation or an asset, devolves general purpose funds to another tier of
    government, pays for the <b style="display:inline;color:var(--ink);font-family:inherit;
    font-size:inherit;text-transform:none;letter-spacing:0">capacity of the delivery system
    rather than the benefit</b>, discharges the state&rsquo;s obligation to its own serving
    or retired staff, services its own debt, or is an accounting head.
    <p style="margin:8px 0 0">That last clause is the one that does the work and the one
    this register got wrong. We labelled seven states against this wording. We labelled
    eight later states against a looser sentence that admitted &ldquo;a service&rdquo;.
    That sentence lets in a helpline, a creche, an anganwadi&rsquo;s running costs and an
    agricultural extension wing. We read sixty-nine published rows again against the
    wording above, and fifty-six changed side. Until then, the headline number added two
    different definitions together and did not say so.</p>
  </div>

  <div class="warnbox">
    <b>How to read a score, and how not to</b>
    The five tests are asked in order and a state that fails one is never asked the rest,
    so an unasked test shows as {"&middot;&middot;&middot;"} and is never counted as a
    failure. That is why the scores are out of different numbers: Gujarat is 2 of 3 and not
    2 of 5, because nobody knows whether Gujarat's names are English: the question
    stopped being answerable one test earlier. <b>Do not read the count as a ranking of
    transparency.</b> It measures one thing, whether a machine can read what a state
    publishes, and a state can publish a great deal that a machine cannot read.
    <p style="margin:8px 0 0"><b style="display:inline;color:var(--ink);font-family:inherit;
    font-size:inherit;text-transform:none;letter-spacing:0">Listing a state and accusing a
    portal are different claims, and all {word(leg.get("states_built")).lower()} states now
    make both.</b> Each state has a classifier, tested against that state&rsquo;s own
    labels. Every row at the state&rsquo;s publishing bar has a label. {LABELLED_BY} So the precision
    behind an absence claim is a count, and each error has a name. To call a directorate a
    hidden scheme is a false accusation, and these states clear that bar. The table above
    links each state&rsquo;s full budget book. The classifier decides which lines this
    register calls schemes. The other lines of the book stay on the state&rsquo;s page.</p>
    <p style="margin:8px 0 0"><b style="display:inline;color:var(--ink);font-family:inherit;
    font-size:inherit;text-transform:none;letter-spacing:0">Uttar Pradesh is here without
    clearing the English test, and it is the only one.</b> The largest state in India
    publishes its budget in Hindi and in nothing else. For that reason it was a refusal,
    until we checked the reason. The check went the other way: myScheme does not list Uttar
    Pradesh&rsquo;s schemes in English either. It lists them in romanised Hindi: Kanya
    Sumangala Yojana, Berojgari Bhatta Yojna. So the two lists differ only in SCRIPT. A
    change of script is mechanical. A translation would be a claim about meaning, and this
    register does not make one. This page shows its 5,831 names as the state wrote them,
    each with a romanisation labelled as derived.
    <p style="margin:8px 0 0">The last test is the strictest, and it separates the states
    that a machine can read. The book prints its own totals, and our reading must agree with
    <em>all</em> of them. Karnataka and Andhra Pradesh fail because their books print no
    totals, so nothing can check our reading against the source. Delhi and Uttarakhand fail
    because their printed totals do not close. These are different failures. The table
    cannot show the difference, but the sentence beside each state does.</p>
  </div>
</section>"""


def classifier_note(cls, floor_sentence):
    """The precision-and-recall paragraph, in the words the project has settled on.

    Precision here is a COUNT and the wording has to keep saying so, because every reader's
    prior is that a percentage on a page like this is an estimate. Recall goes in the same
    breath as precision, and the floor is illustrated with the largest scheme the classifier
    THREW AWAY rather than a small one, because every incentive in a project like this pulls
    toward quoting the flattering number.
    """
    v = cls.get("validation", {})
    cen = v.get("at_publish_threshold_census", {})
    return (f'Precision at the published bar is {cen.get("precision", 0):.1%}, and that is a '
            f'count rather than an estimate: every row scoring at or above the coverage '
            f'threshold carries a label, so the errors in this table are '
            f'{num(cen.get("not_schemes"))} named ones. Validated against '
            f'{num((cls.get("ground_truth") or {}).get("labelled"))} labels in all. '
            f'{LABELLED_BY} '
            f'Recall is {v.get("at_publish_threshold", {}).get("recall", 0):.0%}, measured on '
            f'the stratified sample alone, so this is a floor and never a total. '
            f'{floor_sentence}')


def absent_rows(cls, limit=None):
    """The rows one state's classifier will stand behind, as table HTML.

    The four states that had a hand-written section on /divergence rendered these four
    different ways, which is three more than the evidence supports: every classifier emits
    the same fields, and the differences were leftovers from the order the states were
    built in rather than anything the states publish differently.
    """
    rows = cls.get("absent_distinct") or []
    rows = sorted(rows, key=lambda r: -(r.get("be_lakh") or 0))
    if limit:
        rows = rows[:limit]
    out = []
    for r in rows:
        why = "; ".join(w for _, w in (r.get("evidence") or []) if w)
        ident = r.get("code") or r.get("key") or ""
        money = inr(round((r["be_lakh"] or 0) / 100)) if r.get("be_lakh") else NIL
        out.append(
            f'<tr><td>{e(r.get("name") or "")}'
            + (f' <span class="acr">{e(str(ident))}</span>' if ident else "")
            + f'</td><td class="num">{money}</td>'
            f'<td class="num">{r.get("score")}</td>'
            f'<td class="lg-why">{e(why) if why else NIL}</td></tr>')
    return "".join(out), len(cls.get("absent_distinct") or [])


def page_state(key, state, d, leg_row, cls=None):
    """One state's budget book as published, for a state with no classifier yet.

    This is the register's weaker claim rendered in full: these are the lines the state
    files at the level it files schemes at, its own names, codes, heads of account and
    figures, with its own caveat about what else sits at that level. Nothing on this page
    calls a row a scheme and nothing here is an absence claim.
    """
    rows = d.get("entries") or []
    rec = d.get("reconciliation") or {}

    def total(o, field):
        n = 0
        if isinstance(o, dict):
            if isinstance(o.get(field), int):
                n += o[field]
            for v in o.values():
                n += total(v, field)
        elif isinstance(o, list):
            for v in o:
                n += total(v, field)
        return n

    checked, failed = total(rec, "checked"), total(rec, "failed")
    money = sum(r["be_lakh"] for r in rows if isinstance(r.get("be_lakh"), (int, float)))

    # Anchors unique on the page: a Devanagari name strips to nothing in slug_for, which
    # gave 5,153 of Uttar Pradesh's 5,831 rows the same few ids. The romanised name stands
    # in for it, and rows that still collide are told apart by their own key.
    def base_anchor(r):
        name = r.get("name") or ""
        if not re.search(r"[A-Za-z]", name):
            name = r.get("name_latin") or name
        return slug_for(f"{name} {one(r, 'ident') or ''}")
    taken = collections.Counter(base_anchor(r) for r in rows)

    def line(r):
        ident = one(r, "ident") or ""
        anchor = base_anchor(r)
        if taken[anchor] > 1:
            anchor = f"{anchor[:71]}-{hashlib.sha1(json.dumps(r.get('key') or r, sort_keys=True, default=str).encode()).hexdigest()[:8]}"
        sub = ""
        # Uttar Pradesh publishes only in Hindi, so the romanisation is what an English
        # reader can scan; Haryana prints a paragraph of purpose against most schemes.
        # Both go under the name rather than in a column, because only two states have
        # either and a mostly empty column reads as missing data.
        if r.get("name_latin"):
            sub += f'<div class="sub2">{e(r["name_latin"])}</div>'
        if r.get("purpose"):
            sub += f'<div class="sub2">{e(r["purpose"])}</div>'
        amt = (inr(round(r["be_lakh"] / 100))
               if isinstance(r.get("be_lakh"), (int, float)) and r["be_lakh"] else NIL)
        return (f'<tr id="{e(anchor)}"><td>{e(r.get("name") or "")}{sub}</td>'
                f'<td class="nowrap"><code>{e(str(ident))}</code></td>'
                f'<td class="muted">{e(str(one(r, "department") or ""))}</td>'
                f'<td class="num alloc">{amt}</td></tr>')

    body = "".join(line(r) for r in rows)

    # A classified state says how its lines were judged; an unclassified one says that they
    # were not. Both are on the same page because the page is the state's book either way.
    scored = bool((cls or {}).get("all_entries"))
    if scored:
        val = ((cls or {}).get("validation") or {})
        v = val.get("at_publish_threshold_census") or {}
        # Recall belongs beside precision on every state page and not only on the four
        # /divergence writes out in full, because the two numbers are only honest together:
        # precision says how much of this table is right, recall says how much of the state's
        # book never reached it. And it says what it is measured ON, because the audit census
        # is chosen on the classifier's own output and counting it there inflated seven of
        # these states by as much as 41 points.
        rc = (val.get("at_publish_threshold") or {}).get("recall")
        recall_note = (
            f' Recall is {rc:.0%}, measured on the stratified sample alone, so this table is '
            f'a floor on what {e(state)} funds and never a total.' if rc is not None else "")
        scored_note = (
            f'{num(cls.get("classified_scheme"))} of these {num(len(rows))} lines clear the '
            f'bar this register uses before it will call a line a scheme, and every one at '
            f'or above that bar carries a label, so its precision is a count rather '
            f'than an estimate: {v.get("precision", 0):.1%} on '
            f'{num(v.get("rows"))} rows, with {num(v.get("not_schemes"))} named errors. '
            f'{LABELLED_BY}{recall_note} '
            f'The rest of the book is on this page because {e(state)} published it, not '
            f'because this register calls it anything.')
    else:
        scored_note = (
            "A classifier separates a scheme from a budget head. Each state publishes "
            "different evidence, so each state gets its own classifier, tested against hand "
            f"labels. {e(state)} does not have one yet. Until it does, this register lists "
            "what the state names. It does not say that a portal hides any row, because "
            "that is an accusation and needs counted precision behind it.")

    checks = ""
    if checked:
        checks = (f"The book prints its own totals. This reading agrees with "
                  f"<b>{num(checked - failed)} of {num(checked)}</b> of them"
                  + (f". The data lists the {num(failed)} that disagree."
                     if failed else ", with none left over."))
    # THE ABSENCE CLAIM, on the state's own page and on all fifteen.
    #
    # It used to live on /divergence and only for Karnataka, Andhra Pradesh, Kerala and
    # Tamil Nadu, which were the first four classified. Eleven more states have had the same
    # claim behind them for weeks with nowhere to read it, and /divergence was making the
    # same argument five times over. The claim belongs beside the book it is drawn from.
    absent_block = ""
    if scored and (cls or {}).get("absent_distinct"):
        arows, an = absent_rows(cls)
        acr = sum((r.get("be_lakh") or 0) for r in cls["absent_distinct"]) / 100
        biggest = max(cls["absent_distinct"], key=lambda r: r.get("be_lakh") or 0)
        floor = (f"The largest of them is {e(biggest.get('name') or '')}, at "
                 f"{inr(round((biggest.get('be_lakh') or 0) / 100))} crore.")
        absent_block = f"""
<section class="sec">
  <h2>Funded by {e(state)}, listed by no national portal</h2>
  <div class="sec-note">{num(an)} of the {num(cls.get("classified_scheme"))} lines that
    clear the bar &middot; {inr(round(acr))} crore &middot; joined against myScheme&rsquo;s
    own records for {e(state)}</div>
  <p class="standfirst">These are the rows this register will stand behind: {e(state)}&rsquo;s
  budget funds them, this page names them, and no national portal lists them.</p>
  <div class="tscroll"><table aria-label="Schemes funded by this state and absent from myScheme">
    <thead><tr><th>In {e(state)}&rsquo;s budget, absent from myScheme</th>
      <th class="num">2026&ndash;27 (&#8377; cr)</th><th class="num">Score</th>
      <th>Why it scores as a scheme</th></tr></thead>
    <tbody>{arows}</tbody>
  </table></div>
  <div class="warnbox">
    <b>This is a floor, and its errors are counted rather than estimated</b>
    {classifier_note(cls, floor)}
  </div>
</section>"""

    return f"""
<div class="eyebrow">Route &middot; /state/{e(key)}</div>
<h1 class="pagetitle">{e(state)}&rsquo;s budget, as {e(state)} publishes it</h1>
<p class="standfirst">{num(len(rows))} lines, at the level this state files schemes at.
This page makes one claim and it is a small one: {e(state)}&rsquo;s own budget names these.
It does not say which are schemes a citizen can apply to, and none of them is named as
hidden anywhere on this site.</p>

<div class="census">
  <div class="cell"><div class="k">Lines named</div><div class="v">{num(len(rows))}</div>
    <div class="n">{e(str(d.get("cycle") or ""))}</div></div>
  <div class="cell"><div class="k">With a figure</div>
    <div class="v">{num(sum(1 for r in rows if r.get("be_lakh")))}</div>
    <div class="n">a provision this cycle</div></div>
  <div class="cell"><div class="k">Together</div>
    <div class="v">{inr(round(money / 100)) if money else NIL}</div>
    <div class="n">crore, not a state total</div></div>
  <div class="cell"><div class="k">Printed totals checked</div>
    <div class="v">{num(checked) if checked else NIL}</div>
    <div class="n">{num(failed)} disagree</div></div>
</div>

<div class="warnbox">
  <b>What one row here is, in this state&rsquo;s own terms</b>
  {e(d.get("caveat") or "")}
  {'<p style="margin:8px 0 0">' + checks + '</p>' if checks else ''}
</div>

<div class="warnbox">
  <b>{"How these lines are judged" if scored else "Why there is no score against any of these"}</b>
  {scored_note}
  {'<p style="margin:8px 0 0">' + e(leg_row.get("why") or "") + '</p>' if leg_row else ''}
</div>

{absent_block}

<section class="sec">
  <h2>Every line, as published</h2>
  <div class="sec-note">{e(d.get("source") or "")}</div>
  <div class="tscroll"><table id="stbl" aria-label="Every line in this state's budget book">
    <thead><tr><th>Name</th><th>Code</th><th>Filed under</th>
      <th class="num">2026&ndash;27 (&#8377; cr)</th></tr></thead>
    <tbody>{body}</tbody>
  </table></div>
</section>"""


def page_states(leg):
    """A directory of the states, because there was no route to any of them.

    Fifteen state pages existed and nothing linked to them except one table halfway down
    /divergence. They hold the register's largest single body of evidence, every line of
    fifteen budget books, and a reader who did not already know they were there had no way
    to find out. The navigation had four entries and none of them was the states.

    The seven that refuse are listed here too, and not in a footnote. A state whose budget
    cannot be read is not a gap in this register: it is the finding, and it belongs in the
    same list as the states that yielded rather than in a paragraph about them.
    """
    states = (leg or {}).get("states") or []
    by_key = {r.get("key"): r for r in states}

    built, refused = [], []
    for key, name in sorted(STATE_OF.items(), key=lambda kv: kv[1]):
        row = by_key.get(key) or {}
        cls = load(f"data/{key}/classification.json", {}) or {}
        sd = load(f"data/{key}/schemes.json", {}) or {}
        if not sd.get("entries"):
            continue
        absent = cls.get("absent_distinct") or []
        v = (cls.get("validation") or {})
        cen = v.get("at_publish_threshold_census") or {}
        built.append({
            "key": key, "name": name,
            "lines": len(sd["entries"]),
            "bar": cls.get("classified_scheme"),
            "absent": len(absent),
            "cr": sum((r.get("be_lakh") or 0) for r in absent) / 100,
            "precision": cen.get("precision"),
            "recall": (v.get("at_publish_threshold") or {}).get("recall"),
            "cleared": row.get("cleared"), "why": row.get("why") or "",
        })
    for r in states:
        if not r.get("built"):
            refused.append(r)
    refused.sort(key=lambda r: (-(r.get("cleared") or 0), r.get("state") or ""))

    built.sort(key=lambda r: -r["absent"])
    # Counted, not typed: the warnboxes below quote Kerala and two refused states, and the
    # typed figures (37 of Kerala's lines, Gujarat's 394, Himachal's 174) had gone stale.
    kl = next((b for b in built if b["key"] == "kerala"), {})
    by_name = {r.get("state"): r for r in states}
    gj, hp = by_name.get("Gujarat") or {}, by_name.get("Himachal Pradesh") or {}
    # The two conditional cells are computed first. Written inline, Python joined the
    # adjacent f-strings before the conditional, so a state with no precision lost its
    # <tr>, name and counts along with the cell.
    brows = ""
    for b in built:
        prec = f'{b["precision"]:.1%}' if b["precision"] is not None else NIL
        rec = f'{b["recall"]:.0%}' if b["recall"] is not None else NIL
        brows += (
            f'<tr><td><a href="{link("state/" + b["key"] + ".html")}">{e(b["name"])}</a></td>'
            f'<td class="num">{num(b["lines"])}</td>'
            f'<td class="num">{num(b["bar"])}</td>'
            f'<td class="num hi">{num(b["absent"])}</td>'
            f'<td class="num">{inr(round(b["cr"])) if b["cr"] else NIL}</td>'
            f'<td class="num">{prec}</td><td class="num">{rec}</td>'
            f'<td class="lg-why">{e(b["why"])}</td></tr>')

    # NOT A TABLE. A refusal is the most important thing on this page and it was a cell
    # four columns wide: the state, a score, a word, and a sentence squeezed against the
    # edge. What a reader needs is what the state publishes, exactly where the reading
    # stops, how many schemes are behind it, and what would change it, and none of those
    # fits in a cell. The counts are the two national sources' own, because for a state
    # whose budget cannot be read those are the only numbers anybody has.
    ref_dbt = sum(r.get("dbt_state_schemes") or 0 for r in refused)
    ref_ms = sum(r.get("myscheme_records") or 0 for r in refused)
    rblocks = ""
    for r in refused:
        dbt, ms = r.get("dbt_state_schemes"), r.get("myscheme_records")
        counts = ""
        if dbt or ms:
            counts = (
                f'<div class="ref-n">'
                f'<div><b>{num(dbt) if dbt else NIL}</b><span>DBT Bharat counts</span></div>'
                f'<div><b>{num(ms) if ms else NIL}</b><span>myScheme lists</span></div>'
                f'<div><b>{NIL}</b><span>this register can read</span></div></div>')
        fix = r.get("what_would_change_it")
        rblocks += (
            f'<div class="ref">'
            f'<div class="ref-hd"><h3>{e(r.get("state") or "")}</h3>'
            f'<span class="ref-stop">stops at <b>{e(str(r.get("failed_at") or ""))}</b>'
            f' &middot; {r.get("cleared")} of {r.get("tests_run")} tests asked</span></div>'
            f'{counts}'
            f'<p class="ref-why">{e(r.get("why") or "")}</p>'
            + (f'<p class="ref-fix"><b>What would change it.</b> {e(fix)}</p>' if fix else "")
            + '</div>')

    tot_absent = sum(b["absent"] for b in built)
    tot_cr = sum(b["cr"] for b in built)
    tot_lines = sum(b["lines"] for b in built)

    return f'''
<div class="eyebrow">Route &middot; /states</div>
<h1 class="pagetitle">The states, one page each</h1>
<p class="standfirst">{num(len(built))} states publish a budget this register can read, and
every line of every one of them is on this site. {num(len(refused))} more publish one it
cannot. Both facts are below, in the same table shape, because a state that cannot be read
is a finding and not an omission.</p>

<div class="census">
  <div class="cell"><div class="k">States read</div><div class="v">{num(len(built))}</div>
    <div class="n">of {num(len(built) + len(refused))} surveyed</div></div>
  <div class="cell"><div class="k">Budget lines held</div>
    <div class="v">{num(tot_lines)}</div><div class="n">as each state published them</div></div>
  <div class="cell"><div class="k">Funded and unlisted</div>
    <div class="v">{num(tot_absent)}</div><div class="n">across all {num(len(built))}</div></div>
  <div class="cell"><div class="k">Together</div>
    <div class="v">{inr(round(tot_cr))}</div><div class="n">crore of provision</div></div>
</div>

<section class="sec">
  <h2>The states this register can read</h2>
  <div class="sec-note">Ordered by how many schemes each one funds that no national portal
    lists &middot; open a state for its whole book</div>
  <div class="tscroll"><table id="stix" aria-label="Every state with a budget this register reads">
    <thead><tr><th>State</th><th class="num">Lines in the book</th>
      <th class="num">Clear the bar</th><th class="num">Funded and unlisted</th>
      <th class="num">&#8377; crore</th><th class="num">Precision</th>
      <th class="num">Recall</th><th>What its book is</th></tr></thead>
    <tbody>{brows}</tbody>
  </table></div>
  <div class="warnbox">
    <b>Do not rank the states by the fourth column</b>
    It is a floor set by how much evidence a state prints, not a measure of how much it
    hides. Kerala publishes {num(kl.get("lines"))} plan lines and this register will stand behind {num(kl.get("absent"))} of them;
    that is a fact about how much the Kerala plan document proves, not about Kerala.
    Precision is a count in every row, recall is measured on each state&rsquo;s stratified
    sample alone, and both are explained on the state&rsquo;s own page.
  </div>
</section>

<section class="sec" id="refused">
  <h2>The states it cannot</h2>
  <div class="sec-note">Surveyed against the same five tests and stopped at one of them
    &middot; DBT Bharat counts {num(ref_dbt)} state schemes between them and myScheme lists
    {num(ref_ms)} &middot; this register can read none of either</div>
  <p class="standfirst">A machine cannot read these budgets, and they are the most important
  thing on this page. A citizen of each state cannot check the budget either. The cause is
  how the state saved the file.</p>
  {rblocks}
  <div class="warnbox">
    <b>The two numbers above a refusal are not this register&rsquo;s, and they disagree</b>
    When a machine can read a state&rsquo;s budget, this register is a third source. It can
    then say which of the other two is closer. For these states that is not possible. Only
    DBT Bharat&rsquo;s count and myScheme&rsquo;s remain, and they disagree about every
    state. myScheme lists {num(gj.get("myscheme_records"))} schemes for Gujarat and DBT counts
    {num(gj.get("dbt_state_schemes"))}. For Himachal Pradesh the numbers are
    {num(hp.get("myscheme_records"))} and {num(hp.get("dbt_state_schemes"))}. Each budget holds the number that would settle the
    question, and a machine cannot read it.
    <p style="margin:8px 0 0">A refusal is about the DOCUMENT. This register does not
    accuse any of these states of hiding anything, and it makes no claim about what the
    documents hold. If a machine cannot read a budget one scheme at a time, it cannot read
    the budget in any other way. This register does not guess at the contents.</p>
  </div>
</section>
'''


def page_audit(cag, audited):
    """The CAG's audit catalogue, and which schemes in this register it has audited.

    A catalogue and never a finding. What a report CONCLUDED is the CAG's to publish and
    nothing here reads, quotes or characterises it. What this adds is the list of what has
    been audited, which the CAG does not publish as a list and which today means paging
    through 2,804 entries by hand.
    """
    if not cag or not cag.get("entries"):
        return ('<div class="eyebrow">Route &middot; /audit</div>'
                '<h1 class="pagetitle">The audit catalogue is not built yet</h1>'
                '<p class="standfirst">Run <code>collect/cag.py</code> then '
                '<code>parse/cag.py</code>.</p>')
    reports = cag["entries"]
    total = cag.get("reports") or len(reports)

    def tally(field, top=None):
        t = collections.Counter(str(r.get(field) or "not stated") for r in reports)
        items = t.most_common(top) if top else sorted(t.items(), key=lambda kv: (-kv[1], kv[0]))
        return items

    def bars(items, n):
        top = max((v for _, v in items), default=1)
        return "".join(
            f'<tr><td>{e(k)}</td><td class="num">{num(v)}</td>'
            f'<td><span class="barfill" style="width:{max(2, round(v * 100 / top))}%"></span></td>'
            f'</tr>' for k, v in items[:n])

    years = collections.Counter()
    for r in reports:
        m = re.search(r"\b(19|20)\d{2}\b", str(r.get("tabled") or ""))
        if m:
            years[m.group(0)] += 1
    recent = [(y, years[y]) for y in sorted(years)[-14:]]

    sch = (audited or {}).get("schemes") or {}
    audited_rows = "".join(
        f'<tr><td>{e(name)}</td><td class="num">{len(v)}</td>'
        f'<td class="muted lg-why">'
        + "; ".join(f'{e(x["audit_type"] or "audit")} &middot; {e(x["government"] or "")}'
                    f' &middot; {e(x["tabled"] or "")}' for x in v[:4])
        + '</td><td>' + " ".join(
            f'<a href="{e(x["detail_url"])}" rel="noopener">report</a>' for x in v[:4])
        + "</td></tr>"
        for name, v in sorted(sch.items(), key=lambda kv: (-len(kv[1]), kv[0])))

    # THE CATALOGUE IS DATA, NOT DOM, exactly as the census table is. 2,804 rows shipped as
    # HTML made this page 1,074 KB, eight times the overview, which carries 10,598 rows in
    # 131 KB by shipping SEED_ROWS and fetching the rest. The same machinery here, plus the
    # filters the page was already computing tallies for and then not offering: a reader
    # who can see that Kerala has 103 reports could not ask to see them.
    def rowdict(r):
        # Raw, escaped where it is drawn: escaped here, audit.json carried "&amp;" in 152
        # titles and the page drew them unescaped.
        return [r["title"][:220], r.get("government") or "", r.get("audit_type") or "",
                r.get("sector") or "", r.get("tabled") or "", r.get("detail_url") or ""]

    page_audit.rowdata = [rowdict(r) for r in reports]

    # The report's own page on cag.gov.in, not its PDF. The CAG moves its PDFs between
    # CDN hosts: the host in the 17 October 2026 archive stopped resolving within two weeks,
    # and the same files reappeared on another. The page is keyed on the report's id and
    # always links the current file.
    def rowhtml(d):
        title, gov, kind, sec, tab, url = d
        return (f'<tr><td>{e(title)}</td><td>{e(gov)}</td><td>{e(kind)}</td>'
                f'<td>{e(sec)}</td><td class="nowrap">{e(tab)}</td>'
                f'<td>{f"""<a href="{e(url)}" rel="noopener">CAG</a>""" if url else NIL}</td></tr>')

    rows = "".join(rowhtml(d) for d in page_audit.rowdata[:SEED_ROWS])

    def opts(field, label):
        seen = sorted({str(r.get(field) or "").strip() for r in reports} - {""})
        return (f'<select id="a{label}" class="form-control" aria-label="{label}">'
                f'<option value="">Any {label}</option>'
                + "".join(f'<option>{e(v)}</option>' for v in seen) + "</select>")

    audfilters = (opts("government", "government") + opts("audit_type", "kind")
                  + opts("sector", "sector"))

    return f"""
<div class="eyebrow">Route &middot; /audit</div>
<h1 class="pagetitle">What the CAG has audited, which is not published as a list anywhere</h1>
<p class="standfirst">The Comptroller and Auditor General of India has tabled
{num(total)} audit reports. The catalogue says what each report is about. It does not say
which reports are about a scheme, and you cannot search it for that. This page gives that
list.</p>

<div class="callout">
  <div class="big">{num((audited or {}).get("schemes_audited"))} schemes in this register
  have been audited by the CAG, across {num((audited or {}).get("joins_published"))}
  reports.</div>
  <div class="cite">{e((audited or {}).get("rule", ""))} &middot; every join read by a model (Claude)
  &middot; the catalogue&rsquo;s row count reconciles against the total the CAG&rsquo;s own
  site prints</div>
</div>

<div class="warnbox">
  <b>A catalogue, and never a finding</b>
  {e(cag.get("scope_note", ""))}
</div>

<section class="sec">
  <h2>Schemes this register holds that the CAG has audited</h2>
  <div class="sec-note">{num((audited or {}).get("joins_published"))} of
    {num((audited or {}).get("joins_considered"))} joins any rule produced &middot; the
    rest were measured and rejected</div>
  <p class="standfirst">The list is short on purpose. An audit joined to the wrong scheme
  puts a false fact on that scheme&rsquo;s page. A missing audit is a gap that a later
  pass can close.</p>
  <div class="tscroll"><table id="audsch" aria-label="Schemes in this register the CAG has audited">
    <thead><tr><th>Scheme</th><th class="num">Reports</th><th>Type, government, tabled</th>
      <th>Read it</th></tr></thead>
    <tbody>{audited_rows}</tbody>
  </table></div>
  <div class="warnbox">
    <b>Why so few, and which rules were thrown away to get here</b>
    {e((audited or {}).get("method_note", ""))}
  </div>
</section>

<section class="sec">
  <h2>What the catalogue is made of</h2>
  <div class="sec-note">{num(total)} reports &middot; the crawl&rsquo;s own count checks
    against the total the CAG&rsquo;s site prints on every page</div>
  <div class="census">
    <div class="cell"><div class="k">Reports</div><div class="v">{num(total)}</div>
      <div class="n">tabled, all years</div></div>
    <div class="cell"><div class="k">With a PDF</div>
      <div class="v">{num(cag.get("with_a_pdf"))}</div><div class="n">linked from its CAG page</div></div>
    <div class="cell"><div class="k">Could name a scheme</div>
      <div class="v">{num(cag.get("with_a_subject"))}</div>
      <div class="n">title minus its boilerplate</div></div>
    <div class="cell"><div class="k">Governments</div>
      <div class="v">{num(len(cag.get("by_government") or {}))}</div>
      <div class="n">Union and states</div></div>
  </div>
  <div class="twocol">
    <div><h3 class="subh">By kind of audit</h3>
      <div class="tscroll"><table class="mini"><tbody>{bars(tally("audit_type"), 8)}</tbody></table></div></div>
    <div><h3 class="subh">By government, ten most audited</h3>
      <div class="tscroll"><table class="mini"><tbody>{bars(tally("government", 10), 10)}</tbody></table></div></div>
    <div><h3 class="subh">By sector</h3>
      <div class="tscroll"><table class="mini"><tbody>{bars(tally("sector", 10), 10)}</tbody></table></div></div>
    <div><h3 class="subh">Tabled, by year</h3>
      <div class="tscroll"><table class="mini"><tbody>{bars(recent, 14)}</tbody></table></div></div>
  </div>
</section>

<section class="sec">
  <h2>Every report in the catalogue</h2>
  <div class="sec-note">As the CAG publishes it &middot; title, government, kind, sector,
    the date it was tabled, and where to read it</div>
  <div class="filters afilters">
    <input id="aq" type="search" placeholder="Search a report title&hellip;"
      aria-label="Search audit report titles">
    {audfilters}
    <span class="count" id="acount" role="status" aria-live="polite">{num(total)} reports</span>
    <button id="aclear" class="tbtn" type="button">clear</button>
  </div>
  <div class="tscroll"><table id="audall" aria-label="Every audit report in the CAG catalogue">
    <thead><tr><th>Report</th><th>Government</th><th>Kind</th><th>Sector</th>
      <th>Tabled</th><th>Read</th></tr></thead>
    <tbody id="audbody">{rows}</tbody>
  </table></div>
  <div id="amore" class="more" hidden></div>
  <p class="railnote" id="anote">The {SEED_ROWS} rows above ship with the page; the rest
  arrive as data. Every one of the {num(total)} is in <a href="audit.json">audit.json</a>,
  and the filters read the CAG&rsquo;s own fields.</p>
</section>

<script>
(function(){{
  var tb=document.getElementById('audbody'), q=document.getElementById('aq'),
      c=document.getElementById('acount'), sent=document.getElementById('amore'),
      sel={{government:document.getElementById('agovernment'),
           kind:document.getElementById('akind'),
           sector:document.getElementById('asector')}};
  var rows=[],vis=[],drawn=0,WIN={WINDOW};
  var esc=function(v){{return String(v==null?'':v)
      .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}};
  var norm=function(v){{return String(v||'').toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();}};

  function html(r){{
    return '<tr><td>'+esc(r[0])+'</td><td>'+esc(r[1])+'</td><td>'+esc(r[2])+'</td>'
      +'<td>'+esc(r[3])+'</td><td class="nowrap">'+esc(r[4])+'</td>'
      +'<td>'+(r[5]?'<a href="'+esc(r[5])+'" rel="noopener">CAG</a>'
                   :'<span class="nil">&middot;&middot;&middot;</span>')+'</td></tr>';
  }}
  function draw(reset){{
    if(reset){{ drawn=0; tb.innerHTML=''; }}
    var next=Math.min(vis.length, drawn+WIN);
    if(next<=drawn) return;
    var h='';
    for(var i=drawn;i<next;i++) h+=html(vis[i]);
    tb.insertAdjacentHTML('beforeend',h);
    drawn=next;
    sent.hidden = drawn>=vis.length;
  }}
  function apply(){{
    var t=norm(q.value).split(' ').filter(Boolean),
        g=sel.government.value, k=sel.kind.value, sc=sel.sector.value;
    vis=rows.filter(function(r){{
      if(g && r[1]!==g) return false;
      if(k && r[2]!==k) return false;
      if(sc && r[3]!==sc) return false;
      if(!t.length) return true;
      var h=r[6];
      for(var i=0;i<t.length;i++) if(h.indexOf(t[i])<0) return false;
      return true;
    }});
    c.textContent = vis.length.toLocaleString('en-IN')+' of '
                  + rows.length.toLocaleString('en-IN')+' reports';
    draw(true);
  }}
  fetch('audit.json').then(function(r){{return r.json();}}).then(function(d){{
    rows=d.rows.map(function(v){{ v[6]=norm(v[0]+' '+v[1]+' '+v[3]); return v; }});
    apply();
  }}).catch(function(){{
    var n=document.getElementById('anote');
    if(n) n.textContent='The catalogue data did not load, so filtering is unavailable. '
                       +'The first rows are above.';
  }});
  [q,sel.government,sel.kind,sel.sector].forEach(function(el){{
    el.addEventListener('input',apply);
  }});
  document.getElementById('aclear').addEventListener('click',function(){{
    q.value=''; sel.government.value=''; sel.kind.value=''; sel.sector.value=''; apply();
  }});
  if(window.IntersectionObserver){{
    new IntersectionObserver(function(es){{ if(es[0].isIntersecting) draw(false); }},
      {{rootMargin:'600px'}}).observe(sent);
  }}
}})();
</script>"""


def myscheme_state_counts(entries, census=None):
    """State -> how many STATE schemes myScheme lists for it.

    Count state schemes, not state TAGS. The census facet is a beneficiary tag and all
    711 central schemes carry one, so reading it as a per-state scheme count folds
    central schemes into every state's number. Almost all are tagged "All" and drop out
    here, but a few are pinned to named states: Karnataka's facet of 60 is 56 state
    schemes plus 4 central ones. Comparing a mixed number against DBT's state-scheme
    count compares different things while claiming to expose exactly that error. /findings
    read the facet while /divergence counted, and the two pages disagreed (60 against 56).
    """
    ms = {}
    for en in (entries or []):
        if en.get("level_value") == "central" or not en.get("on_myscheme"):
            continue
        st = en.get("state")
        for n in (st if isinstance(st, list) else [st] if st else []):
            if n and n != "All":
                ms[n] = ms.get(n, 0) + 1
    if not ms:   # no unified entries passed; fall back to the facet rather than blank
        ms = dict((census or {}).get("facets", {}).get("beneficiaryState", {}))
    return ms


def page_divergence(census, dbt, reg=None, cls=None, entries=None, leg=None):
    """Two questions, kept apart: how many schemes a state has, and which are unlisted.

    The per-state table and the unlisted-schemes table were both built into a local named
    `rows`, and the second assignment won. For every build until this was caught, the
    table headed "State | myScheme | DBT Bharat" rendered 69 Union Budget lines: PM-KISAN
    appeared under a column headed State. The page's own thesis was the thing missing
    from it. Both tables now carry distinct names.
    """
    ds = (dbt or {}).get("states", {})

    ms = myscheme_state_counts(entries, census)

    state_rows = ""
    for n in sorted(set(ms) | set(ds)):
        if n == "All":
            continue
        a, b = ms.get(n), ds.get(n)
        gap = f"{b - a:+,}" if a is not None and b is not None else '<span class="nil">...</span>'
        direction = ("DBT higher" if a and b and b > a
                     else "myScheme higher" if a and b and a > b else "not comparable")
        state_rows += (f'<tr><td>{e(n)}</td><td class="num">{num(a)}</td>'
                       f'<td class="num">{num(b)}</td><td class="num">{gap}</td>'
                       f'<td class="muted">{e(direction)}</td></tr>')

    # The variance finding. A count gap between two portals can always be argued away as
    # different units. A gap WITHIN one portal cannot: these are all myScheme's own
    # numbers, counted the same way on the same day.
    def pair(a, b):
        x, y = ms.get(a, 0), ms.get(b, 0)
        return (a, x, b, y, x / y) if y else (a, x, b, y, None)
    pairs = [pair(*p) for p in (("Gujarat", "Karnataka"),
                                ("Uttarakhand", "Uttar Pradesh"),
                                ("Goa", "Telangana"),
                                ("Haryana", "Punjab"))]
    pair_rows = "".join(
        f'<tr><td>{e(a)}</td><td class="num">{num(x)}</td><td>{e(b)}</td>'
        f'<td class="num">{num(y)}</td>'
        f'<td class="num">{f"{r:.1f}&times;" if r else "..."}</td></tr>'
        for a, x, b, y, r in pairs)
    total_ms, total_ds = sum(ms.values()), sum(v for v in ds.values() if v)
    higher = sum(1 for n in ms if ds.get(n) and ds[n] > ms[n])

    # The fifteen states' absence claims live on the fifteen state pages now. This page
    # keeps the ARGUMENT -- four sources disagree, seven states cannot be read -- and stops
    # re-making it four times with four hand-written tables. The totals below are the same
    # claim summed, and they are counted from the classifications rather than typed.
    states_built = states_absent = 0
    states_cr = 0.0
    for _k in sorted(STATE_OF):
        _c = load(f"data/{_k}/classification.json", {}) or {}
        _a = _c.get("absent_distinct") or []
        if not _c.get("all_entries"):
            continue
        states_built += 1
        states_absent += len(_a)
        states_cr += sum((r.get("be_lakh") or 0) for r in _a) / 100

    # Funded, monitored, and never announced. The strongest thing the union registry
    # says: these are named as schemes by at least two government sources and carry a
    # Budget allocation, and the government's own citizen-facing portal does not list
    # them at all.
    unlisted_section = ""
    if reg and cls:
        unlisted_rows = "".join(
            f'<tr><td>{e(u["name"])}</td>'
            f'<td class="num">{inr(u["be_cr"])}</td>'
            f'<td class="num">{u["score"]}</td>'
            f'<td class="muted" style="font-size:12px">'
            f'{e("; ".join(w for _, w in u.get("evidence", []) if not _.startswith("-"))[:96])}</td></tr>'
            for u in cls.get("unlisted_schemes", []))
        v = cls.get("validation", {})
        thr = cls.get("publish_threshold", 4)
        prec = next((r["precision"] for r in cls.get("threshold_sweep", [])
                     if r["threshold"] == thr), None)
        unlisted_section = f"""
<section class="sec">
  <h2>Funded, monitored, and never announced</h2>
  <div class="sec-note">Union registry across four government sources &middot;
    {num(reg.get('national_entries'))} entries against myScheme's
    {num(reg.get('myscheme_entries'))}</div>
  <p class="standfirst">Some schemes are funded but never announced to citizens. That is a
  stronger finding than any missing field. A count that starts from myScheme&rsquo;s
  {num(reg.get('myscheme_entries'))} records cannot see these schemes.</p>
  <div class="tscroll"><table>
    <thead><tr><th>Funded and classified a scheme, absent from myScheme</th>
      <th class="num">BE 2026&ndash;27 (&#8377; cr)</th><th class="num">Score</th>
      <th>Why it scores as a scheme</th></tr></thead>
    <tbody>{unlisted_rows}</tbody>
  </table></div>
  <div class="warnbox">
    <b>How these were separated from budget heads, and how often that is wrong</b>
    Statement 4B mixes welfare schemes with infrastructure and accounting heads like
    &ldquo;Road Works&rdquo;, &ldquo;Rolling Stock&rdquo;, &ldquo;Manufacturing
    Suspense&rdquo;, none of which a citizen applies to. A classifier scores each line on
    independent signals: named in DBT Bharat&rsquo;s list (+3), Centrally Sponsored (+2),
    benefit words in the name (+2), has an outcome framework (+1), asset or accounting
    words (&minus;3), capital-heavy demand (&minus;2). This page shows the arithmetic for
    every line, so anyone can check the verdict.
    <p style="margin:8px 0 0">We tested the classifier against myScheme membership. At the
    F1-optimal threshold of 2, precision is {v.get('precision', 0):.0%}. This table uses the
    stricter threshold of {thr}, where precision is {f"{prec:.0%}" if prec is not None else "&hellip;"}. To name a scheme as missing
    is an accusation, so the table uses the high-precision end. The recall figure is a
    floor. When the classifier calls a line a scheme and myScheme lacks it, the classifier
    can be right and the portal incomplete. That is the subject of this page. Some errors
    remain, and you can see them above: &ldquo;Space Technology&rdquo; should not be
    here.</p>
  </div>
</section>"""

    return f"""
<div class="eyebrow">Route &middot; /divergence</div>
<h1 class="pagetitle">Three sources, one question, different answers</h1>
<p class="standfirst">How many welfare schemes does a given state have? Every central
government portal that answers this question answers it differently, and no portal
acknowledges the others exist. The prior question is whether the state's own answer can be
read at all, and for {word((leg or {}).get("states_refused", 0)).lower()} states in
{num((leg or {}).get("states_surveyed"))} it cannot.</p>

{legibility_section(leg)}

<div class="callout">
  <div class="big">Karnataka lists {num(ms.get("Karnataka"))} state schemes on one
  government portal and {num(ds.get("Karnataka"))} on another.</div>
  <div class="cite">myScheme state-level records tagged Karnataka &middot; DBT Bharat
  state dashboard scode=Mjk &middot; both from the same snapshot</div>
</div>

<p>Across {num(len([n for n in ms if ds.get(n)]))} states and union territories, DBT
Bharat names more schemes than myScheme in {num(higher)} of them, and myScheme names
more in the rest. Neither portal is a superset of the other, so a reader cannot pick one
and be done.</p>

<div class="tscroll"><table>
  <thead><tr><th>State or UT</th><th class="num">myScheme</th><th class="num">DBT Bharat</th>
    <th class="num">Gap</th><th>Direction</th></tr></thead>
  <tbody>{state_rows}</tbody>
  <tfoot><tr><td>All states and UTs</td><td class="num">{num(total_ms)}</td>
    <td class="num">{num(total_ds)}</td>
    <td class="num">{total_ds - total_ms:+,}</td><td class="muted"></td></tr></tfoot>
</table></div>

<div class="warnbox">
  <b>These are different units, so do not read the gap as error</b>
  {e((dbt or {}).get('caveat', ''))}
  Neither number is wrong. The finding is that both are published as
  &ldquo;schemes&rdquo; with nothing saying they count different things.
</div>

<section class="sec">
  <h2>The same portal, counted the same way, disagreeing with itself</h2>
  <div class="sec-note">myScheme state-level records only &middot; one snapshot</div>
  <p class="standfirst">Someone can always explain a gap between two portals as a
  difference in units. That explanation fails for a gap <em>inside</em> one portal. Every number below is
  myScheme&rsquo;s own, counted the same way on the same day.</p>
  <div class="tscroll"><table>
    <thead><tr><th>State</th><th class="num">Schemes</th><th>Compared with</th>
      <th class="num">Schemes</th><th class="num">Ratio</th></tr></thead>
    <tbody>{pair_rows}</tbody>
  </table></div>
  <p>Uttarakhand is a tenth of Uttar Pradesh by population. Goa is smaller than most
  Indian cities. No plausible policy difference runs an order of magnitude in that
  direction. So these ratios show how much each state has loaded onto a central portal,
  and say little about how much welfare it runs.</p>
  <div class="warnbox">
    <b>What this register can and cannot itemise</b>
    For central schemes the Union Budget supplies an independent list of names, so a
    scheme missing from myScheme can be named, and
    {num(len((cls or {}).get("unlisted_schemes", [])))} of them are named on this page.
    DBT Bharat publishes a per-state <em>count</em> and no state scheme list, so nothing
    central can itemise the shortfall of
    {num(sum(max(0, (ds.get(n) or 0) - v) for n, v in ms.items() if ds.get(n)))} schemes
    across the {num(higher)} states where DBT counts more.
    <p style="margin:8px 0 0">To name them, this register reads each state&rsquo;s own
    budget, one state at a time. There is no common format, and a state may not publish a
    readable budget at all. <a href="/states">/states</a> shows the
    {num(states_built)} states a machine can read and the states it cannot.</p>
  </div>
</section>

<section class="sec">
  <h2>The same claim, for {word(states_built).lower()} states, on {word(states_built).lower()} pages</h2>
  <div class="sec-note">{num(states_built)} states read &middot; {num(states_absent)} schemes
    funded and listed by no national portal &middot; {inr(round(states_cr))} crore</div>
  <p class="standfirst">Each state&rsquo;s absence claim is on that state&rsquo;s own page,
  beside the budget book it comes from.</p>
  <p><a class="jump" href="/states">All {num(states_built)} states, one page each &rarr;</a></p>
</section>

<div class="warnbox">
  <b>This register published its own recall too high, and this is the corrected number</b>
  We measure every state twice. The first measure is a stratified probability sample of the
  whole budget book. The second is an <em>audit census</em>: Claude, an AI model, labels every row at or
  above the publishing bar. The census makes the precision above a count, not an estimate.
  Until this month, seven states divided their recall by both sets together. Every row in
  an audit census is above the bar, so each one added a hit to the top and the bottom of
  the fraction. The number then grew with the size of the audit, and not with how much of
  the book the classifier finds. When we ranked those seven states by census size, the
  order matched their recall order almost exactly. That showed the error. Recall now
  divides by the stratified sample alone, and it fell in all seven states: Uttar Pradesh
  from 90% to 44%, Uttarakhand from 75% to 34%, Telangana from 91% to 62%. The published
  schemes did not change, and no precision changed. Only the claim about how much each
  table leaves out changed, and it is now lower.
</div>

{unlisted_section}
"""


# Only true connectives. "National", "Mission" and "Scheme" stay in, because real
# acronyms include them: MGNREGA is Mahatma Gandhi NATIONAL Rural Employment...
_ACR_SKIP = {"of", "and", "for", "the", "a", "an", "in", "to", "&"}


def acronym_keys(name):
    """Searchable acronym forms for a scheme name.

    Bracketed asides are stripped first, which is the whole trick for FAME: the official
    title is "...Manufacturing of (Hybrid and) Electric Vehicle", and keeping the bracket
    yields FAMHEV, which nobody types. Initials are then taken from the first few word
    offsets, because a leading "Scheme"/"National" often is not in the acronym, and every
    prefix of four or more characters is indexed, because these names are routinely
    shortened further than their own initials go.
    """
    n = re.sub(r"\(.*?\)", " ", name or "")
    n = re.sub(r"[^A-Za-z0-9\s]", " ", n).lower()
    words = [w for w in n.split() if w not in _ACR_SKIP and len(w) > 1]
    # Two offsets and short prefixes only. The full sweep (three offsets, prefixes to
    # ten characters) added 90 KB gzipped, a third of the page, for coverage nobody had
    # asked for; acronyms people actually type are four to six letters.
    keys = set()
    for start in (0, 1):
        ini = "".join(w[0] for w in words[start:])
        for k in range(4, min(len(ini), 6) + 1):
            keys.add(ini[:k])
    return keys


def where(entry):
    """Where a scheme applies, as a place rather than a tier.

    "State or UT" tells a reader nothing they wanted to know. The state is recorded on
    every myScheme entry and was being thrown away in favour of its level. Central
    schemes are nationwide except for 21 that name particular states, and 14 entries
    name several, so both cases are shown rather than flattened.
    """
    st = entry.get("state")
    names = [x for x in (st if isinstance(st, list) else [st] if st else []) if x]
    named = [x for x in names if x != "All"]
    lvl = entry.get("level_value")

    if lvl == "central":
        if not named:
            return "Central", "nationwide"
        head = named[0] if len(named) == 1 else f"{len(named)} states"
        return "Central", head
    if named:
        head = named[0] if len(named) == 1 else f"{named[0]} +{len(named)-1}"
        return head, "state or UT"
    # Two different silences, and they must not read the same. The Budget and DBT name a
    # scheme and its money and never where it applies, so those entries have nowhere to
    # get a state from. Three myScheme records carry no level either, which is a gap in
    # the portal rather than an absence of a record, and saying "no myScheme record"
    # about them would have been false.
    if entry.get("checks"):
        return entry.get("level") or "not stated", "not recorded on myScheme"
    return "not stated", "no myScheme record"


def where_full(entry):
    """Every state named, for the scheme page where there is room to list them."""
    st = entry.get("state")
    names = [x for x in (st if isinstance(st, list) else [st] if st else []) if x]
    named = [x for x in names if x != "All"]
    if not named:
        return "Nationwide" if entry.get("level_value") == "central" else ""
    return ", ".join(named)


def _load_match():
    """The project's own matcher, loaded by path because parse/ is not a package."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "scheme_match", os.path.join(os.path.dirname(HERE), "parse", "match.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


_M = _load_match()
probably_same, _m_tokens = _M.probably_same, _M.tokens
_m_skeleton, _m_acronyms = _M.skeleton, _M.acronyms

# The four national sources. Every state is added to this from STATE_OF below, so a state
# cannot be listed on the site and missing from the badge that says where its row came
# from: keeping two hand-written lists is how Delhi reached the register and crashed the
# build on a KeyError.
SOURCE_LABEL = {"myscheme": "myScheme", "budget": "Union Budget",
                "outcome": "Outcome Budget", "dbt": "DBT Bharat", "cag": "CAG audit reports"}


def slug_for(name):
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:80] or "unnamed"


def unify(checks, registry, classification):
    """One row per scheme across every source, not one per myScheme record.

    A scheme present only in the Budget or the DBT list still exists; treating myScheme
    as the universe was the register mirroring a portal rather than describing a country.
    Entries with no myScheme record carry no documentation checks, and must not be shown
    as 0 of 9 — that reads as a verdict on the scheme when it is a statement about which
    portal lists it.
    """
    by_slug = {c["slug"]: c for c in (checks or {}).get("schemes", [])}
    # Keyed on the line, not the name: twelve "Actual Recoveries (CS)" in twelve demands
    # were given whichever one's verdict came last.
    cls = {(c["name"], c.get("demand_no"), c.get("statement")): c
           for c in (classification or {}).get("all_lines", [])}
    out = []
    for en in (registry or {}).get("entries", []):
        srcs = en.get("sources", {})
        ms = srcs.get("myscheme")
        base = by_slug.get((ms or {}).get("slug")) if ms else None
        bud = srcs.get("budget") or {}
        verdict = (cls.get((bud.get("name"), bud.get("demand_no"), bud.get("statement"))) or {}).get("verdict")
        # Made unique once, in build(), after the state entries join: collisions are rare
        # and usually mean a missed merge, so the suffix is a visible marker.
        sl = base["slug"] if base else slug_for(en["name"])
        gov = (srcs.get("cag") or {}).get("government") if not base else None
        out.append({
            "name": en["name"],
            "slug": sl,
            "on_myscheme": bool(base),
            "checks": base,
            "sources": sorted(srcs.keys()),
            "level": (base or {}).get("level") or ((ms or {}).get("level")),
            "org": (base or {}).get("org"),
            "category": (base or {}).get("category"),
            "level_value": (base or {}).get("level_value")
                           or {None: None, "Central": "central"}.get(gov, "state"),
            "state": (base or {}).get("state") or ([gov] if gov not in (None, "Central") else None),
            "audience": (base or {}).get("audience"),
            "beneficiaries": (base or {}).get("beneficiaries") or [],
            "be_cr": bud.get("be_cr"),
            "demand_no": bud.get("demand_no"),
            "statement": bud.get("statement"),
            "classified": verdict,
            "detail": {k: v for k, v in srcs.items()},
        })
    return out


# Schemes a state's own budget names, promoted to first-class entries.
#
# They used to exist only as rows inside a table on /divergence, which meant Gruha Jyothi had
# no URL: it could not be linked, bookmarked, searched or found by anyone who knew its name.
# A register whose stated purpose is surfacing what is hard to find cannot hold 2,000 schemes
# that have no address.
#
# THE BAR HERE IS NOT THE BAR ON /divergence, and the difference is the point. That page says
# "this scheme is funded and no citizen-facing portal lists it", which is an accusation, so it
# runs at a threshold bought with heavy loss of recall: 38 of Kerala's 2,629 rows. This says
# "the state's budget names this as a scheme", which is a weaker claim with a different cost
# of error. Listing a directorate here is an annoyance; naming one as hidden is a false
# accusation. So the listing bar is the F1 optimum and the page says which bar a scheme
# cleared.
#
# Rows already matched to a myScheme record are skipped, because those schemes have a page.
STATE_OF = {"karnataka": "Karnataka", "andhra": "Andhra Pradesh",
            "kerala": "Kerala", "tamilnadu": "Tamil Nadu",
            "maharashtra": "Maharashtra", "odisha": "Odisha",
            "westbengal": "West Bengal", "telangana": "Telangana",
            "punjab": "Punjab", "jharkhand": "Jharkhand", "tripura": "Tripura",
            "delhi": "Delhi", "haryana": "Haryana", "uttarakhand": "Uttarakhand",
            "uttarpradesh": "Uttar Pradesh", "chhattisgarh": "Chhattisgarh"}

SOURCE_LABEL.update({k: f"{v} Budget" for k, v in STATE_OF.items()})


# A state with no classifier is listed from its own budget book and makes NO claim about
# which of its rows are schemes. That is the two-bar principle applied to the code rather
# than only described in the prose: for eight states this file required a classifier before
# it would list anything at all, which gated the weak claim behind the strong claim's
# machinery and left 16,689 reconciled budget lines invisible.
#
# The claims are genuinely different sizes. "Punjab's budget names this" needs Punjab's
# budget and nothing else. "Punjab funds this and no portal lists it" is an accusation and
# needs a classifier with counted precision. The first is publishable today and the second
# is not, and conflating them cost the register two thirds of what it had read.
#
# What an unclassified row must therefore never do is call itself a scheme. Every one of
# these states files establishment heads at the same level as schemes and every one of
# their parsers says so in its own caveat; that caveat is carried onto the page.
#
# One field name per state, because the states publish different things and a common
# schema would mean publishing the poorest common denominator. The fallbacks are in the
# order the states are most specific: a named department beats a demand number.
FIELD = {
    "ident": ("key", "code", "hoa", "narrative_code"),
    # Deliberately NOT demand or part. Those are numbers, and a column headed Department
    # showing "1" is worse than one showing nothing: it looks like data. Uttarakhand
    # publishes no department against a scheme at all and gets a blank, which is true.
    "department": ("department", "departments", "group", "minor_head_name"),
    "purpose": ("purpose",),
    "sector": ("sector",),
    "heads": ("hoas", "head_of_account", "hoa", "major_head"),
    "books": ("books", "statements", "grants", "demands"),
}


def field(row, which):
    """First populated field from the fallback list, as a scalar or a list."""
    for k in FIELD[which]:
        v = row.get(k)
        if v in (None, "", [], {}):
            continue
        if isinstance(v, (list, tuple)):
            return [str(x) for x in v if x not in (None, "")]
        # Always a string. A state that files its schemes under a numbered demand hands
        # back an int here, and one int among several thousand strings sorts the whole
        # organisation index into a TypeError at build time.
        return str(v)
    return None


def disambiguate(entries):
    """Give every page whose slug another page shares a suffix from what identifies it:
    a state row's own key, or a Budget line's demand and statement. Numbering collisions
    by position (-2, -3) made a URL mean whichever row sorted second this month: 1,150
    pages were renumbered on every build, among them twelve "Actual Recoveries (CS)"
    lines in twelve demands. Whatever still collides is numbered by build() as before."""
    groups = collections.defaultdict(list)
    for en in entries:
        groups[en["slug"]].append(en)
    for sl, group in groups.items():
        if len(group) < 2:
            continue
        for en in group:
            b = (en.get("detail") or {}).get("budget") or {}
            tag = en.get("row_key") or (
                f"demand {b['demand_no']} {(b.get('statement') or '')[-2:]}" if b.get("demand_no") else "")
            if tag:
                # The suffix is kept whole and the name trimmed: slug_for stops at 80
                # characters, and a long name lost the very suffix that told it apart.
                suffix = slug_for(tag)
                if len(suffix) > 24:
                    # Andhra's key is department and name: as a suffix it doubled the URL.
                    suffix = hashlib.sha1(str(tag).encode()).hexdigest()[:8]
                en["slug"] = f"{sl[:79 - len(suffix)].rstrip('-')}-{suffix}"


def state_slug(state, r):
    """A state row's URL: state, name and identifier, all of them stable month to month.

    The name is the romanised one where the printed name has no Latin letter: slug_for
    strips Devanagari to nothing, so 5,153 of Uttar Pradesh's rows were "uttar-pradesh-"
    plus a code that several share, and the build numbered the collisions by position. A
    row added or dropped then moved every later URL onto a different scheme. The
    identifier falls back to the row's key where it has no code: Chhattisgarh's rows have
    only a key, and 149 of its pages were "chhattisgarh-N"."""
    name = r.get("name") or ""
    if not re.search(r"[A-Za-z]", name):
        name = r.get("name_latin") or name
    ident = r.get("code") or r.get("hoa") or (r.get("hoas") or [None])[0] or r.get("key")
    return slug_for(f"{state} {name} {ident or ''}")


def one(row, which):
    v = field(row, which)
    return (v[0] if v else None) if isinstance(v, list) else v


# What a state writes when it is paying its share of a CENTRAL scheme. "(60% Swachh Bharat
# Mission (Gramin))" and "CSS-State Share-NRLM" are not Kerala schemes and Karnataka schemes;
# they are those states' slices of one national scheme that already has a page here. Left in,
# they gave the register 554 duplicate pages and a reader searching Swachh Bharat four results
# for one scheme.
#
# The marker is the state's own, not a guess: it prints the funding split because it has to.
CSS_MARK = re.compile(r"\bCSS\b|central\s*share|state\s*share|\(\s*\d{2,3}\s*%|"
                      r"\d{2,3}\s*%\s*(?:css|centrally|central|state)", re.I)


def strip_css(name):
    n = re.sub(r"\(?\s*\d{2,3}\s*%[^)]*\)?", " ", name or "")
    n = re.sub(r"\bCSS\s*[-:]?\s*(?:central|state)?\s*share\s*[-:]?\s*", " ", n, flags=re.I)
    n = re.sub(r"\bCSS\b\s*[-:]?\s*", " ", n, flags=re.I)
    return re.sub(r"\s+", " ", n).strip(" -:()")


# How many ranked candidates a name is compared against before the register decides it is
# new. Measured, not guessed: at 40 the whole build takes about as long as it did before
# any of this, and raising it to 200 changed no verdict on the 16,689 rows the eight
# unclassified states add.
CAND_CAP = 40


def unclassified_state(load, key, state, already_held, sectors):
    """A state read but not yet classified, listed straight from its own budget book.

    No score, no verdict, and no claim that a row is a scheme: `classified` stays None and
    the page carries the state's own caveat instead of a classifier's arithmetic. What IS
    claimed is exactly what the state published, which is the whole of the listing bar.

    Rows the register already holds are still dropped, by the same matcher the classified
    states use. A row matching a myScheme record is that scheme and gets no second page,
    and this is the only place the two paths must agree: a state where dedup ran on a
    classifier flag and one where it ran on the matcher would double-count schemes across
    the register's own total.
    """
    d = load(f"data/{key}/schemes.json", {}) or {}
    rows = d.get("entries") or []
    caveat = d.get("caveat")
    out = []
    # These rows do NOT get a page each, and the reason is not the file limit that found
    # it. A budget line with no classifier behind it has a name, a code, a head of account
    # and a figure, which is a table row's worth of fact; giving each one its own page
    # would dress a row up as a record. They live on their state's register page, where a
    # reader can also see what sits beside them in the state's own book. Cloudflare Pages
    # caps a deployment at 20,000 files and 16,689 of these took it to 23,955, which is how
    # the question got asked.
    for r in sorted(rows, key=lambda x: str(x.get("key") or x.get("code") or x.get("name"))):
        name = (r.get("name") or "").strip()
        if len(name) < 5:
            continue
        if CSS_MARK.search(name):
            bare = strip_css(name)
            if not bare or already_held(bare):
                continue
        elif already_held(name):
            continue
        ident = one(r, "ident")
        heads = field(r, "heads")
        out.append({
            "name": name,
            "slug": slug_for(f"{state} {name} {ident or ''}"),
            "href": "state/" + key + "#" + slug_for(f"{name} {ident or ''}"),
            "on_myscheme": False,
            "checks": None,
            "sources": [key],
            "level": "State or UT",
            "level_value": "state",
            "org": one(r, "department") or "",
            "category": sectors.get(f"{key}|{r.get('key') or r.get('code')}"),
            "state": [state],
            "audience": None,
            "beneficiaries": [],
            "be_cr": round(r["be_lakh"] / 100, 2) if r.get("be_lakh") else None,
            "demand_no": None,
            "statement": None,
            "classified": None,
            "state_source": {
                "state": state, "code": ident, "purpose": one(r, "purpose"),
                "sector": one(r, "sector"),
                "books": field(r, "books") or [],
                "heads": heads if isinstance(heads, list) else ([heads] if heads else []),
                "score": None, "evidence": [], "publishable": False, "bar": None,
                # The two fields that make this row honest about what it is.
                "unclassified": True,
                "caveat": caveat,
                # Uttar Pradesh publishes in Hindi and in nothing else, so its name is
                # Devanagari and the romanisation is what an English reader can search.
                "name_latin": r.get("name_latin"),
            },
            "detail": {},
        })
    return out


def state_entries(load, known_names=(), sectors=None):
    sectors = sectors or {}
    # A token index, because 554 centrally sponsored shares against 5,451 held schemes is
    # 3 million comparisons and the same index that makes parse/registry.py finish in
    # seconds makes this finish at all. Keyed on skeletons and acronyms as well as tokens,
    # because an index that under-retrieves silently decides the answer.
    known = list(known_names)
    idx = {}
    for i, nm in enumerate(known):
        for k in (set(_m_tokens(nm)) | {_m_skeleton(t) for t in _m_tokens(nm)}
                  | {a for a in _m_acronyms(nm) if len(a) >= 5}):
            idx.setdefault(k, set()).add(i)

    def already_held(name):
        """Is this state row a scheme the register already holds under another name?

        Candidates are RANKED by how many index keys they share and then capped, which is
        the difference between this finishing and not. A word like development or scheme or
        yojana is in thousands of names, so a bare union of the index buckets hands back
        several thousand candidates for an ordinary row, and 16,689 rows against that is
        tens of millions of calls to a string-similarity function. The build did not finish
        in ten minutes.

        The cap is safe in the direction that matters. Every rule in probably_same that can
        fire needs more than one word in common: containment needs all the content words of
        the shorter name, the skeleton rule needs two skeletons to line up, and the acronym
        rules need a written acronym, which is itself an index key. A pair sharing exactly
        one common key is a pair the comparator was going to reject.
        """
        keys = (set(_m_tokens(name)) | {_m_skeleton(t) for t in _m_tokens(name)}
                | {a for a in _m_acronyms(name) if len(a) >= 5})
        hits = collections.Counter()
        for k in sorted(keys):
            hits.update(idx.get(k, ()))
        # Ranked on (shared keys, index) and NEVER on Counter.most_common. Ties there are
        # broken by insertion order, insertion order comes from iterating a set of strings,
        # and string set order changes between runs with hash randomisation. That made the
        # cap keep a different 40 candidates each build: the site went 23,916 pages, then
        # 23,900, then 23,799, from identical data. parse/registry.py had the same bug and
        # the same cause, and this is the same fix: sort by something total.
        ranked = sorted(hits.items(), key=lambda kv: (-kv[1], kv[0]))[:CAND_CAP]
        return any(probably_same(name, known[i])[0] for i, n in ranked if n >= 2)

    out = []
    for key, state in sorted(STATE_OF.items()):
        cls = load(f"data/{key}/classification.json", {}) or {}
        if not cls.get("all_entries"):
            out += unclassified_state(load, key, state, already_held, sectors)
            continue
        # From the classification, not from a dict in this file. The bar is the
        # classifier's decision and every one of them publishes it now; holding a second
        # copy here meant the site and the data could disagree about which rows the site
        # lists, and anything else reading the JSON had to guess. parse/cag_join.py guessed
        # by skipping the seven states whose files did not carry it.
        bar = cls.get("listing_threshold")
        if bar is None:
            raise SystemExit(f"{key}: classification.json carries no listing_threshold. "
                             f"The bar is the classifier's to publish, not this file's.")
        matched_flag = f"in_myscheme_{key}"
        for r in sorted(cls.get("all_entries") or [], key=lambda x: str(x.get("key") or x.get("hoa") or x.get("name"))):
            if r.get("score", -99) < bar or r.get(matched_flag):
                continue
            # A centrally sponsored share whose parent scheme this register already holds is
            # that scheme, and gets no second page. One whose parent is NOT held is kept,
            # because then the state's books are the only place it appears at all.
            if CSS_MARK.search(r["name"] or ""):
                bare = strip_css(r["name"])
                if not bare or already_held(bare):
                    continue
            out.append({
                "name": r["name"],
                "slug": state_slug(state, r),
                "row_key": r.get("key") or r.get("code") or r.get("hoa"),
                "on_myscheme": False,
                "checks": None,
                "sources": [key],
                "level": "State or UT",
                "level_value": "state",
                "org": r.get("department") or "",
                # Derived by parse/sector.py where it could decide, and left blank where it
                # could not. Kerala's own sector is still NOT used as the value: measured at
                # 0.444, because Kerala's axis is who the money is for and myScheme's is what
                # it buys, so Kerala's biggest bucket is mostly scholarships the shared
                # vocabulary calls Education. Mixing
                # Kerala's 36 values with myScheme's 13 gave the filter 49 options that do
                # not describe one taxonomy: "Social Justice Programme" and "Social welfare
                # & Empowerment" are different vocabularies, and a reader picking one would
                # silently exclude the other's schemes. Kerala's own sector is on its scheme
                # pages, labelled as the state's filing rather than a shared axis.
                "category": sectors.get(f"{key}|{r.get('key') or r.get('hoa')}"),
                "state": [state],
                "audience": None,
                "beneficiaries": [],
                "be_cr": round(r["be_lakh"] / 100, 2) if r.get("be_lakh") else None,
                "demand_no": None,
                "statement": None,
                # Deliberately NOT r["verdict"]. That field is the ACCUSATION bar's answer,
                # and a row here may sit above the listing bar and below it, at which point
                # labelling the page "classified as a budget head" contradicts the page's
                # own existence. The two bars are explained in the state block instead.
                "classified": None,
                "state_source": {
                    "state": state, "code": r.get("code"), "purpose": r.get("purpose"),
                    "sector": r.get("sector"), "books": r.get("books") or [],
                    "heads": r.get("hoas") or ([r["hoa"]] if r.get("hoa") else []),
                    "score": r.get("score"), "evidence": r.get("evidence") or [],
                    "publishable": r.get("verdict") == "scheme",
                    "bar": bar,
                    # Carried as the unclassified path carries it: UP's 5,831 rows each
                    # have a romanised name, and the state block's "Romanised" row was dead.
                    "name_latin": r.get("name_latin"),
                },
                "detail": {},
            })
    return out


def pill_group(gid, label, options):
    """A single-choice filter as pills.

    Pills rather than a <select> wherever the axis has a handful of values: the options
    are the information — how many schemes each source lists, how many are badly
    documented — and a closed dropdown hides exactly that. Only the
    ministry/department filter stays a select, because 386 options is a list, not a set
    of choices.
    """
    parts = []
    for i, opt in enumerate(options):
        v, lab, n = opt[0], opt[1], opt[-1]
        short = opt[2] if len(opt) == 4 else lab
        on = " on" if i == 0 else ""
        pressed = "true" if i == 0 else "false"
        # "All" always selects everything, and the total is already in the count beside
        # the search box. Repeating it on four pills is width spent saying nothing.
        count = f'<span class="pn">{n:,}</span>' if n is not None and v != "" else ""
        text = (f'<span class="lg">{e(lab)}</span><span class="sm">{e(short)}</span>'
                if short != lab else e(lab))
        parts.append(f'<button type="button" class="pill{on}" data-g="{gid}" '
                     f'data-v="{e(v)}" aria-pressed="{pressed}">{text}{count}</button>')
    btns = "".join(parts)
    # The buttons get their own wrapper so the label can sit on a line of its own when
    # the row scrolls. It used to be position:sticky inside the scroller, which put it
    # on top of the pills as they slid underneath it.
    return (f'<div class="pillgroup" role="group" aria-label="{e(label)}">'
            f'<span class="plabel">{e(label)}</span>'
            f'<div class="pillrow">{btns}</div></div>')


def index_section(entries):
    orgs = {}
    for e_ in entries:
        o = e_.get("org")
        if o:
            k = orgs.setdefault(o, {"n": 0, "kind": "ministry" if str(o).lower().startswith(("ministry", "m/o")) else "department"})
            k["n"] += 1
    order = sorted(orgs.items(), key=lambda kv: (-kv[1]["n"], kv[0]))

    # A combobox, not a select. 386 options is too many to scroll and too many to know
    # by heart, so it has to be both browsable and searchable: <datalist> shows the whole
    # list on focus like a dropdown, narrows as you type, and typing a partial word that
    # matches no option still filters the table by substring. Native, so it keeps
    # keyboard and screen-reader behaviour rather than reimplementing it.
    org_options = "".join(
        f'<option value="{e(nm)}">{e("central ministry" if v["kind"] == "ministry" else "state / UT department")} &middot; {v["n"]:,} schemes</option>'
        for nm, v in order)
    org_select = (
        '<input id="org" list="orglist" autocomplete="off" '
        'placeholder="Any ministry or department: type to filter, or browse" '
        'aria-label="Filter by ministry or department">'
        f'<datalist id="orglist">{org_options}</datalist>'
        '<button type="button" id="orgclear" class="tbtn" hidden>clear</button>')

    st = {}
    for e_ in entries:
        v = e_.get("state")
        for x in (v if isinstance(v, list) else [v] if v else []):
            st[x] = st.get(x, 0) + 1
    # Alphabetical, with the nationwide bucket pinned last because it is not a state.
    #
    # This list was ordered by descending scheme count, which was wrong three times over.
    # A reader arrives knowing which state they want, so frequency order makes them read
    # 31 entries to reach Telangana. Ties had no name tie-break, so Assam and Kerala at 87
    # each, and Jammu and Kashmir and Uttar Pradesh at 47, fell in whatever order the
    # counting dict happened to hold, the same latent non-determinism that made the union
    # registry return a different answer on every run.
    #
    # The third reason is the real one. Putting Gujarat at the top asserts that Gujarat
    # has the most schemes. It has the most myScheme RECORDS, and /divergence exists to
    # argue that this is an artefact of what each state has loaded onto a central portal
    # rather than a fact about the state: Gujarat lists 641 and Karnataka 56, which no
    # policy difference explains. The control was quietly making the claim the rest of the
    # site spends a page disproving. The counts stay in the labels, where they are a
    # figure the reader can weigh, instead of an unlabelled ranking.
    #
    # "All" is myScheme's own label for a nationwide scheme, not a state, so it is named
    # plainly here to stop it reading as "no filter".
    state_select = (
        '<select id="st" aria-label="Filter by state or UT">'
        '<option value="">Any state or UT</option>'
        + "".join(f'<option value="{e(k.lower())}">'
                  f'{e("Nationwide" if k == "All" else k)} ({n:,})</option>'
                  for k, n in sorted(st.items(), key=lambda kv: (kv[0] == "All", kv[0])))
        + '</select>')

    lv = {}
    for e_ in entries:
        v = e_.get("level_value")
        if v:
            lv[v] = lv.get(v, 0) + 1
    LEVEL_LABEL = {"central": "Central", "state": "State or UT"}
    LEVEL_SHORT = {"central": "Central", "state": "State"}
    level_pills = pill_group("lvl", "Level",
                             [("", "All", None)]
                             + [(k, LEVEL_LABEL.get(k, k), LEVEL_SHORT.get(k, k), n)
                                for k, n in sorted(lv.items(), key=lambda kv: -kv[1])])

    # Sector where the listed-by pills used to be. Which sources name a scheme is a question
    # about this register; what a scheme is FOR is a question about the country, and it is
    # the one a person browsing 6,996 schemes actually has. The long names are shortened for
    # the pill because "Banking,Financial Services and Insurance" is a column heading, not a
    # button.
    SECTOR_SHORT = {
        "Social welfare & Empowerment": "Social welfare",
        "Education & Learning": "Education",
        "Agriculture,Rural & Environment": "Agriculture",
        "Business & Entrepreneurship": "Business",
        "Banking,Financial Services and Insurance": "Banking",
        "Skills & Employment": "Skills",
        "Health & Wellness": "Health",
        "Sports & Culture": "Sports",
        "Women and Child": "Women and child",
        "Housing & Shelter": "Housing",
        "Travel & Tourism": "Travel",
        "Science, IT & Communications": "Science and IT",
        "Transport & Infrastructure": "Transport",
        "Public Safety,Law & Justice": "Law and safety",
        "Utility & Sanitation": "Utilities",
    }
    cat = {}
    for e_ in entries:
        c_ = e_.get("category")
        if c_:
            cat[c_] = cat.get(c_, 0) + 1
    no_cat = sum(1 for e_ in entries if not e_.get("category"))
    src_pills = pill_group(
        "cat", "Sector",
        [("", "All", None)]
        + [(k.lower(), k, SECTOR_SHORT.get(k, k), n)
           for k, n in sorted(cat.items(), key=lambda kv: (-kv[1], kv[0]))]
        + ([("!", "Not stated", "Not stated", no_cat)] if no_cat else []))

    AUD = {"person": "People and families", "institution": "Firms and institutions",
           "mixed": "Both", "unstated": "Not stated"}
    aud = {}
    for e_ in entries:
        a = e_.get("audience")
        if a:
            aud[a] = aud.get(a, 0) + 1
    AUD_SHORT = {"person": "People", "institution": "Firms", "mixed": "Both",
                 "unstated": "Unstated"}
    aud_pills = pill_group(
        "aud", "Who it is for",
        [("", "All", None)]
        + [(k, AUD.get(k, k), AUD_SHORT.get(k, k), aud[k])
           for k in ("person", "institution", "mixed", "unstated") if k in aud])

    # Cuts that mean something, not "N or fewer" for every N. Measured: no scheme scores
    # below 2 or above 9, and the mass sits at 5-7, so most of the old dropdown's
    # eleven options selected either everything or nothing.
    # Bands on the same 0 to 100 score the table shows, because a filter that counts
    # checks while the column beside it shows a score asks the reader to hold two scales
    # at once. The boundaries are the old check counts converted, so the populations are
    # unchanged: 4 of 9 is 44, 6 of 9 is 67, 8 of 9 is 89.
    def band(lo, hi):
        return sum(1 for x in entries if x["checks"]
                   and lo <= round(x["checks"]["passed"] * 100 / x["checks"]["total"]) <= hi)
    doc_pills = pill_group(
        "doc", "Score",
        [("", "All", None),
         ("0-44", "44 or below", "under 45", band(0, 44)),
         ("45-66", "45 to 66", "45 to 66", band(45, 66)),
         ("67-88", "67 to 88", "67 to 88", band(67, 88)),
         ("89-100", "89 and above", "89 and up", band(89, 100)),
         ("none", "No record to score", "No record",
          sum(1 for x in entries if not x["checks"]))])

    # Initial rail values, rendered server-side. The rail used to ship "..." for every
    # figure and only fill in when a filter was touched, so the first thing a reader saw
    # was a panel of blanks. It is also what a reader without JS sees, and those numbers
    # are true for the unfiltered page.
    # Round per row, exactly as data-b does, so the server figure and the one the
    # browser recomputes on load are identical and the number does not visibly jump.
    r0_money = sum(round(x["be_cr"]) for x in entries
                   if isinstance(x.get("be_cr"), (int, float)))
    r0_scores = sorted(x["checks"]["passed"] for x in entries if x["checks"])
    r0_med = r0_scores[len(r0_scores) // 2] if r0_scores else None
    r0_src = {k: sum(1 for x in entries if k in x["sources"])
              for k in ("myscheme", "budget", "dbt", "outcome")}
    r0 = {
        "noms": f"{len(entries) - r0_src['myscheme']:,}",
        "unjudged": f"{sum(1 for x in entries if x.get('href')):,}",
        # Expressed the same way as the table's Score column beside it. A rail reading
        # "6 of 9" next to a column reading 67 makes a reader work out that they are the
        # same measure.
        "med": f"{round(r0_med * 100 / 9)}" if r0_med is not None else "...",
        "money": f"&#8377;{inr(r0_money)} cr" if r0_money else "...",
        "sms": f"{r0_src['myscheme']:,}", "sbu": f"{r0_src['budget']:,}",
        "sdb": f"{r0_src['dbt']:,}", "soc": f"{r0_src['outcome']:,}",
    }

    rows = ""
    rowdata = []
    page_index.rowdata = rowdata        # read by build(), as shell.status is
    for e_ in entries:
        slug = e_["slug"]
        c = e_["checks"]
        short = (c or {}).get("short") or ""
        hay = re.sub(r"[^a-z0-9]+", " ",
                     " ".join(x for x in (e_["name"], short, slug) if x).lower()).strip()
        name_n = re.sub(r"[^a-z0-9]+", " ", (e_["name"] or "").lower()).strip()
        # Squashed forms let someone type "pmkisan" and find "PM-KISAN". They also let a
        # substring match run straight across word boundaries, and on a long name that
        # manufactures words nobody wrote: searching "fame" returned an amenities grant and
        # a welfare-board payment, because "of amenities" squashes to "ofamenities" and "of
        # a member" to "ofamember", and both contain it.
        #
        # The name was already capped at 30 characters for this reason and the SLUG was not,
        # which is where the two got in: a state scheme's slug carries its state and its
        # whole name. Same cap on both. Above it the acronym keys still do the work, and
        # nobody types a fifteen-word name with the spaces removed.
        sq = {re.sub(r"[^a-z0-9]", "", x.lower())
              for x in ([short]
                        + ([slug] if len(slug) <= 30 else [])
                        + ([e_["name"]] if len(name_n) <= 30 else [])) if x}
        sq |= acronym_keys(e_["name"])
        if c and c.get("brief"):
            sq |= set(keywords(c["brief"], e_["name"]))
        sq = {x for x in sq if len(x) > 2 and x not in hay.split()}
        acr = f'<span class="acr">{e(short)}</span>' if short and short != e_["name"] else ""
        # Which checks failed lives on the scheme page, where each one has room to say
        # why. Three abbreviated codes in a narrow cell told a reader less than the count
        # already does, and cost the scheme name a seventh of the table.
        # A score out of 100, not "6/9". Two numbers in a narrow cell make a reader do
        # arithmetic on every row to compare two schemes, and the denominator is the same
        # nine checks for every record that has one, so it carries no information per row.
        # It is stated once in the column header and in full on the scheme page.
        score = (f'<b>{round(c["passed"] * 100 / c["total"])}</b>' if c and c.get("total")
                 else '<span class="nil">...</span>')
        # Allocation, blank where none is joined. Showing the gap is the point: a reader
        # who knows a figure exists can then tell us where it is.
        alloc = (f'&#8377;{inr(e_["be_cr"])}' if isinstance(e_.get("be_cr"), (int, float))
                 else '<span class="nil">...</span>')
        w_head, w_sub = where(e_)
        where_cell = (f'<td>{e(w_head)}'
                      + (f'<span class="sub2">{e(w_sub)}</span>' if w_sub else "")
                      + '</td>')
        # Sorts on the raw pass count, which orders identically to the displayed score
        # because the denominator is nine for all 4,771 records that have one, verified
        # rather than assumed. If a check is ever added or removed for some records only,
        # this must become the percentage or the column will sort against what it shows.
        # The filter index is NOT in the DOM. It used to be seven data- attributes a row,
        # 1.8 MB of the 5.5 MB page and 36% of its bytes, on a table the browser already
        # builds 99,000 elements for. It is now one fetched JSON array, aligned to row
        # order and attached to each element once on load, so it travels with the row when
        # sorting reorders the DOM.
        #
        # data-p and data-b stay inline: 139 KB together, and they are what the sortable
        # columns read, so sorting works on the first click rather than after a fetch.
        # ONE COMPACT ARRAY PER ROW, AND NO <tr> FOR MOST OF THEM. The table used to ship
        # every row as HTML: 23,955 rows, 413 bytes each, 9.9 MB of a 10.1 MB page and 98%
        # of its bytes, and 270,443 DOM elements. A trace measured layout updates of
        # 2,094 ms, 1,360 ms and 1,343 ms on UNTHROTTLED desktop for that one table.
        #
        # The rows are now data. The browser renders a window of them and appends more as
        # the reader scrolls, so the DOM holds hundreds of elements instead of a quarter of
        # a million. This also replaces filters.json outright: the filter fields and the
        # display fields were two payloads describing the same rows, and they are one now.
        #
        # Positional, not keyed, because 23,955 copies of seventeen field names is 4 MB of
        # the same words. The order is the contract and `cols` in the JSON records it.
        rowdata.append([
            e_["name"],
            short if short and short != e_["name"] else "",
            e_.get("href") or ("scheme/" + str(slug)),
            e_.get("category") or "",
            w_head, w_sub,
            e_.get("org") or "",
            round(e_["be_cr"]) if isinstance(e_.get("be_cr"), (int, float)) else None,
            (c or {}).get("passed", -1),
            1 if e_.get("href") else 0,
            " ".join(sorted(sq)),
            " ".join(e_["sources"]),
            # NOT the lower-cased org and sector. They were two more copies of two strings
            # already in this row, 824 KB of the payload to save one toLowerCase() call
            # each on load.
            " ".join(x.lower() for x in ((e_.get("state")
                                          if isinstance(e_.get("state"), list)
                                          else [e_.get("state")]) if e_.get("state") else [])),
            e_.get("audience") or "",
            e_.get("level_value") or "",
        ])
        # A seed of real rows so the page is readable before the data lands, so a crawler
        # that runs no JavaScript sees a table rather than an empty one, and so no-JS
        # readers get something instead of nothing. Everything is in the CSV and every
        # scheme has its own page, both linked from the note under the table.
        if len(rowdata) <= SEED_ROWS:
            rows += (f'<tr data-p="{(c or {}).get("passed", -1)}"'
                     + (f' data-b="{e_["be_cr"]:.0f}"'
                        if isinstance(e_.get("be_cr"), (int, float)) else "")
                     + (' data-u="1"' if e_.get("href") else "")
                     + '>'
                     f'<td><a href="{e(e_.get("href") or ("scheme/" + str(slug)))}">'
                     f'{e(e_["name"])}</a>{acr}</td>'
                     f'<td class="muted">{e(e_.get("category") or "")}'
                     + ('' if e_.get("category") else '<span class="nil">not stated</span>')
                     + '</td>'
                     + where_cell
                     + f'<td class="muted">{e(e_.get("org") or "")}</td>'
                     f'<td class="num alloc">{alloc}</td>'
                     f'<td class="num">{score}</td></tr>')

    n = len(entries)
    if not n:
        return ('<section class="sec"><h2>Every scheme</h2><div class="empty">'
                '<span class="big">...</span><b>No registry built yet.</b><br>'
                'Run parse/registry.py.</div></section>')
    # This note used to read "N across four sources" over a count that is not four sources.
    # The four national lists supply the registry union; the rest of this table is fifteen
    # state budget books, which is the half of it a national source never names, and calling
    # the whole thing four-source erased exactly the rows the register exists to surface.
    reg = load("data/registry.json", {}) or {}
    nat, cag_only = reg.get("national_entries") or 0, reg.get("cag_only_entries") or 0
    st_only = max(0, n - nat - cag_only)
    return f"""
<section class="sec schemes" id="schemes">
<div class="sec-note">{n:,} schemes: {nat:,} from the four national sources, myScheme,
  the Union Budget, the Outcome Budget and DBT Bharat, {cag_only:,} named only in CAG audit
  reports, and {st_only:,} that no national source names, read out of
  {word(len(STATE_OF)).lower()} state budget books. Open a scheme to see which checks it
  fails and why. Entries with no myScheme record have nothing to check, which is itself the
  finding.</div>
<div class="filters">
  <input id="q" type="search" placeholder="Search name or acronym, e.g. pm kisan or mgnrega&hellip;"
    aria-label="Search schemes by name, acronym or slug">
  {state_select}
  {org_select}
  <span class="count" id="count" role="status" aria-live="polite" aria-atomic="true">{n:,} schemes</span>
  <a class="dl" href="schemes.csv" download>Download all {n:,} as CSV</a>
  <a class="dl" href="{link("releases.html")}">Releases to cite</a>
</div>
<div class="pills">
  {level_pills}
  {aud_pills}
  {src_pills}
  {doc_pills}
</div>
<div class="workspace">
<div class="wmain">
<div class="tscroll"><table id="tbl" aria-label="Every scheme in the register, filterable">
  <thead><tr><th class="sortable" data-k="n">Scheme</th><th>Sector</th><th>Where</th>
    <th>Ministry / department</th>
    <th class="num sortable" data-k="b">Allocation</th>
    <th class="num sortable" data-k="p" title="Percentage of the nine documentation checks
      this record passes">Score</th></tr></thead>
  <tbody>{rows}</tbody>
</table></div>
<div id="more" class="more" hidden aria-hidden="true"></div>
<noscript><div class="warnbox"><b>This table needs JavaScript to show all
  {n:,} rows</b>The {SEED_ROWS} above are the first of them. Every row is in
  <a href="schemes.csv">the CSV</a>, every scheme has its own page, and each state&rsquo;s
  full budget book is linked from <a href="{link("divergence.html")}">the divergence
  page</a>.</div></noscript>
</div>
<aside class="wrail" aria-label="Statistics for the current selection">
  <div class="railhd">This selection</div>
  <div class="railbig"><span id="rShown">{n:,}</span><span class="railof">of {n:,}</span></div>
  <div class="railrow" title="These rows are absent from myScheme. That is not the same as
    this register saying a portal hides them: see the row below."><span><span class="lg">Not on
    myScheme</span><span class="sm">not listed</span></span><b id="rNoMs">{r0["noms"]}</b></div>
  <div class="railrow" title="Budget lines from states with no classifier yet. This register
    lists what the state names and makes no claim that any of them is a scheme a citizen can
    apply to."><span><span class="lg">Of those, carrying no verdict</span><span class="sm">no
    verdict</span></span><b id="rUnj">{r0["unjudged"]}</b></div>
  <div class="railrow"><span><span class="lg">Median score</span><span class="sm">median</span></span><b id="rMed">{r0["med"]}</b></div>
  <div class="railrow"><span><span class="lg">Allocation known</span><span class="sm">allocated</span></span><b id="rMoney">{r0["money"]}</b></div>
  <div class="railgroup">
    <div class="railhd" style="margin-top:16px">Listed by</div>
    <div class="railrow"><span>myScheme</span><b id="rSms">{r0["sms"]}</b></div>
    <div class="railrow"><span>Union Budget</span><b id="rSbu">{r0["sbu"]}</b></div>
    <div class="railrow"><span>DBT Bharat</span><b id="rSdb">{r0["sdb"]}</b></div>
    <div class="railrow"><span>Outcome Budget</span><b id="rSoc">{r0["soc"]}</b></div>
  </div>
  <a class="railtop" id="toTop" href="#schemes" hidden>&uarr; Back to top</a>
  <a class="railtop" href="{ISSUE_URL}?template=missing-figure.yml"
     target="_blank" rel="noopener">Report a missing or wrong figure</a>
  <div class="railnote">Every figure here follows the filters. Allocation is the
    Budget line for the visible schemes where one is joined; most schemes have none
    published anywhere.</div>
</aside>
</div>
<div class="empty" id="nomatch" hidden>
  <span class="big">...</span>
  <b>Nothing matches those filters.</b>
  <div id="whyempty" style="margin:10px 0 6px"></div>
  <span class="muted">Search ignores punctuation, so <code>pm kisan</code> and
  <code>PM-KISAN</code> are the same.</span>
</div>
<script>
(function(){{
  var tb=document.querySelector('#tbl tbody'),
      empty=document.getElementById('nomatch'),
      q=document.getElementById('q'),og=document.getElementById('org'),
      c=document.getElementById('count'),asc=false,
      state={{lvl:'',src:'',doc:'',aud:''}};
  var norm=function(v){{return v.toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();}};
  var esc=function(v){{return String(v==null?'':v)
      .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}};
  var inr=function(v){{return v.toLocaleString('en-IN');}};

  // ROWS ARE DATA, NOT DOM. The table shipped 23,955 <tr> and cost 270,443 elements and
  // several seconds of layout; it now ships {SEED_ROWS} of them and the rest arrive here.
  // Everything below filters and sorts plain objects and renders a window of the result,
  // appending more as the reader reaches the end.
  var rows=[],FIDX=null,vis=[],drawn=0;
  var ctl=document.querySelectorAll('.pill,#q,#st,#org');
  [].forEach.call(ctl,function(el){{ el.disabled=true; }});

  function rowHtml(r){{
    var money = r.b==null ? '<span class="nil">...</span>' : '&#8377;'+inr(r.b);
    var score = r.p>=0 ? '<b>'+Math.round(r.p*100/9)+'</b>'
                       : '<span class="nil">...</span>';
    return '<tr><td><a href="'+esc(r.href)+'">'+esc(r.n)+'</a>'
      + (r.acr ? '<span class="acr">'+esc(r.acr)+'</span>' : '') + '</td>'
      + '<td class="muted">'+esc(r.cat0)
      + (r.cat0 ? '' : '<span class="nil">not stated</span>') + '</td>'
      + '<td>'+esc(r.wh)+(r.ws ? '<span class="sub2">'+esc(r.ws)+'</span>' : '')+'</td>'
      + '<td class="muted">'+esc(r.o0)+'</td>'
      + '<td class="num alloc">'+money+'</td>'
      + '<td class="num">'+score+'</td></tr>';
  }}

  // Render the first WINDOW of the current selection, then extend on demand. Replacing
  // innerHTML in one assignment rather than appending row by row keeps this to a single
  // layout instead of one per row.
  function draw(reset){{
    if(reset){{ drawn=0; tb.innerHTML=''; }}
    var next=Math.min(vis.length, drawn+{WINDOW});
    if(next<=drawn) return;
    var h='';
    for(var i=drawn;i<next;i++) h+=rowHtml(vis[i]);
    tb.insertAdjacentHTML('beforeend',h);
    drawn=next;
    var s=document.getElementById('more');
    if(s) s.hidden = drawn>=vis.length;
  }}

  fetch('rows.json').then(function(res){{ return res.json(); }}).then(function(d){{
    rows=d.rows.map(function(v){{
      return {{n:v[0],acr:v[1],href:v[2],cat0:v[3],wh:v[4],ws:v[5],o0:v[6],
              b:v[7],p:v[8],u:v[9],
              _f:{{x:v[10],s:v[11],o:(v[6]||'').toLowerCase(),st:v[12],a:v[13],
                   cat:(v[3]||'').toLowerCase(),l:v[14]}},
              _h:norm(v[0]+' '+v[1]+' '+v[10])}};
    }});
    FIDX=true;
    [].forEach.call(ctl,function(el){{ el.disabled=false; }});
    // apply() is called OUTSIDE the promise chain. Called inside it, any error it threw
    // would be caught by the handler below and reported as "the table did not load",
    // which would be a lie about a file that had loaded perfectly. A failure to fetch and
    // a failure to render are different faults and must not share a message.
    setTimeout(function(){{ apply(); }}, 0);
  }}).catch(function(){{
    [].forEach.call(ctl,function(el){{ el.disabled=true; }});
    var w=document.getElementById('whyempty');
    if(w) w.textContent='The table data did not load, so filtering is unavailable. '
                       +'The first rows are below and the CSV has every row.';
  }});

  // Append the next window when the sentinel under the table comes into view.
  var sent=document.getElementById('more');
  if(sent && window.IntersectionObserver){{
    new IntersectionObserver(function(es){{
      if(es[0].isIntersecting) draw(false);
    }},{{rootMargin:'600px'}}).observe(sent);
  }}

  function terms(v){{ return norm(v).split(' ').filter(Boolean); }}

  function docOk(r,v){{
    if(!v) return true;
    var p=r.p;                       // -1 means no myScheme record, nothing to score
    if(v==='none') return p<0;
    if(p<0) return false;
    var s=Math.round(p*100/9), b=v.split('-');
    return s>=+b[0] && s<=+b[1];
  }}
  function apply(){{
    var ts=terms(q.value),o=og.value.trim().toLowerCase(),
        stv=document.getElementById('st').value,shown=0;
    document.getElementById('orgclear').hidden = !o;
    vis=[];
    rows.forEach(function(r){{
      var ok=(!o||r._f.o.indexOf(o)>-1)
             &&(!stv||(r._f.st||'').indexOf(stv)>-1)
             &&(!state.lvl||r._f.l===state.lvl)
             &&(!state.aud||r._f.a===state.aud)
             &&(!state.cat||(state.cat==='!'?!r._f.cat:r._f.cat===state.cat))
             &&docOk(r,state.doc);
      if(ok) for(var i=0;i<ts.length;i++) if(r._h.indexOf(ts[i])<0){{ok=false;break;}}
      if(ok) vis.push(r);
    }});
    shown=vis.length;
    draw(true);
    c.textContent=shown.toLocaleString()+' of {n:,} schemes';
    empty.hidden = shown>0;
    rail(shown);
    recount(ts,o);
    if(!shown) explain(ts,o);
    keepInView();
  }}

  // Filtering 5,395 rows down to 50 collapses the page, and the browser clamps the
  // scroll position to the new maximum. Choosing a state from a few screens down
  // therefore dumped the reader at the footer, looking at the source list, with the
  // results they had just asked for somewhere above them. Nothing scrolled: the page
  // shrank underneath them, which is worse, because there is no movement to explain it.
  //
  // Only correct it when the reader is actually past the results, so this never fires
  // while they are reading rows, and never on every keystroke in the search box, which
  // sits in the sticky bar and is usable from anywhere down the page.
  function keepInView(){{
    var tb=document.getElementById('schemes');
    if(!tb) return;
    // The last matching row may not be rendered yet, so this measures the table itself.
    var bottom=(document.getElementById('tbl')||tb).getBoundingClientRect().bottom;
    if(bottom>0) return;                 // still something to look at on screen
    var reduce=!window.matchMedia
               || window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    tb.scrollIntoView({{block:'start',behavior:reduce?'auto':'smooth'}});
  }}

  function rail(shown){{
    var src={{myscheme:0,budget:0,dbt:0,outcome:0}},money=0,scores=[],unjudged=0;
    vis.forEach(function(r){{
      (r._f.s||'').split(' ').forEach(function(k){{ if(k in src) src[k]++; }});
      if(r.b!=null) money+=r.b;
      if(r.u) unjudged++;
      if(r.p>=0) scores.push(r.p);
    }});
    scores.sort(function(a,b){{return a-b;}});
    var med = scores.length ? scores[Math.floor(scores.length/2)] : null;
    function set(id,v){{ document.getElementById(id).textContent=v; }}
    set('rShown',shown.toLocaleString());
    set('rNoMs',(shown-src.myscheme).toLocaleString());
    set('rUnj',unjudged.toLocaleString());
    set('rMed', med===null ? '...' : Math.round(med*100/9));
    set('rMoney', money ? '₹'+Math.round(money).toLocaleString('en-IN')+' cr' : '...');
    set('rSms',src.myscheme.toLocaleString()); set('rSbu',src.budget.toLocaleString());
    set('rSdb',src.dbt.toLocaleString()); set('rSoc',src.outcome.toLocaleString());
  }}

  // Every pill shows how many rows it would select GIVEN the other filters, so a
  // combination that cannot match reads 0 before it is clicked rather than after.
  // "Central" plus a state department is empty by construction — central schemes carry
  // ministries, state schemes carry departments — and the old static counts hid that.
  function passes(r,ts,o,skip){{
    if(o && skip!=='org' && r._f.o.indexOf(o)<0) return false;
    var sv2=document.getElementById('st').value;
    if(sv2 && skip!=='st' && (r._f.st||'').indexOf(sv2)<0) return false;
    if(skip!=='lvl' && state.lvl && r._f.l!==state.lvl) return false;
    if(skip!=='aud' && state.aud && r._f.a!==state.aud) return false;
    if(skip!=='doc' && !docOk(r,state.doc)) return false;
    if(skip!=='cat' && state.cat && !matchOne(r,'cat',state.cat)) return false;
    for(var i=0;i<ts.length;i++) if(r._h.indexOf(ts[i])<0) return false;
    return true;
  }}
  function matchOne(r,g,v){{
    if(g==='lvl') return !v||r._f.l===v;
    if(g==='aud') return !v||r._f.a===v;
    if(g==='doc') return docOk(r,v);
    if(g==='cat') return v==='!' ? !r._f.cat : (!v || r._f.cat===v);
    // data-s survives without a filter of its own: the rail still counts how many of the
    // current selection are on no citizen-facing portal, which was the one thing the
    // listed-by pills were really for.
    if(!v) return true;
    var have=(r._f.s||'').split(' ');
    return v.charAt(0)==='!' ? have.indexOf(v.slice(1))<0 : have.indexOf(v)>-1;
  }}
  function recount(ts,o){{
    document.querySelectorAll('.pill').forEach(function(b){{
      var g=b.dataset.g,v=b.dataset.v,k=0;
      for(var i=0;i<rows.length;i++){{
        var r=rows[i];
        if(passes(r,ts,o,g)&&matchOne(r,g,v)) k++;
      }}
      var pn=b.querySelector('.pn');
      if(pn) pn.textContent=k.toLocaleString();
      b.classList.toggle('zero',k===0);
    }});
  }}

  // When nothing matches, name the filter that emptied it rather than leaving the
  // reader to guess which of five controls is responsible.
  function explain(ts,o){{
    var bits=[],tries=[];
    if(o) tries.push(['org','ministry or department “'+og.value.trim()+'”']);
    var stEl=document.getElementById('st');
    if(stEl.value) tries.push(['st','state '+stEl.options[stEl.selectedIndex].text]);
    if(state.lvl) tries.push(['lvl','level']);
    if(state.aud) tries.push(['aud','who it is for']);
    if(state.cat) tries.push(['cat','sector']);
    if(state.doc) tries.push(['doc','score']);
    if(ts.length) tries.push(['q','the search “'+q.value.trim()+'”']);
    tries.forEach(function(t){{
      var n=0;
      for(var i=0;i<rows.length;i++){{
        var r=rows[i];
        var ok = t[0]==='q' ? passes(r,[],o,null) : passes(r,ts,t[0]==='org'?'':o,t[0]);
        if(ok) n++;
      }}
      if(n>0) bits.push('drop '+t[1]+' and '+n.toLocaleString()+' match');
    }});
    var el=document.getElementById('whyempty');
    el.textContent = bits.length
      ? 'Try one of these: '+bits.join('; ')+'.'
      : 'No single filter explains it. Several are narrowing at once.';
  }}

  document.querySelectorAll('.pill').forEach(function(b){{
    b.addEventListener('click',function(){{
      var g=b.dataset.g;
      document.querySelectorAll('.pill[data-g="'+g+'"]').forEach(function(o){{
        var on = o===b;
        o.classList.toggle('on',on);
        o.setAttribute('aria-pressed',on?'true':'false');
      }});
      state[g]=b.dataset.v; apply();
    }});
  }});
  q.addEventListener('input',apply);
  og.addEventListener('input',apply); og.addEventListener('change',apply);
  document.getElementById('st').addEventListener('change',apply);
  document.getElementById('orgclear').addEventListener('click',function(){{
    og.value=''; apply(); og.focus();
  }});
  var sortedBy=null;
  document.querySelectorAll('th.sortable').forEach(function(th){{
    th.setAttribute('aria-sort','none');
    th.addEventListener('click',function(){{
      var k=th.dataset.k;
      // Clicking a new column starts ascending rather than inheriting the last
      // column's direction, which is what a reader expects and what the arrow claims.
      asc = (sortedBy===k) ? !asc : true;
      sortedBy=k;
      var g=function(r){{return k==='p'?r.p
                            :k==='b'?(r.b==null?-Infinity:r.b)
                            :r._h;}};
      var cmp=function(a,b){{ var x=g(a),y=g(b);
                             return (x<y?-1:x>y?1:0)*(asc?1:-1); }};
      // Both lists: `rows` so a later filter keeps the order, `vis` so the redraw shows it.
      rows.sort(cmp); vis.sort(cmp);
      draw(true);
      document.querySelectorAll('th.sortable').forEach(function(o){{
        var on = o===th;
        o.classList.toggle('sorted',on);
        o.classList.toggle('desc',on&&!asc);
        o.setAttribute('aria-sort', on ? (asc?'ascending':'descending') : 'none');
      }});
    }});
  }});
  // Publish the sticky filter bar's real height so the table header can sit exactly
  // beneath it at any width, including when the controls wrap.
  var bar=document.querySelector('.filters');
  // Only write when the value actually changed. --filters-h is set on documentElement, so
  // every write invalidates style for the whole document, and the document is 270,000
  // elements. A ResizeObserver fires on load and on every width change, and the unguarded
  // write cost 2,451 ms of forced layout in a trace.
  var lastH=null;
  function measure(){{
    var h=Math.ceil(bar.getBoundingClientRect().height)+'px';
    if(h===lastH) return;
    lastH=h;
    document.documentElement.style.setProperty('--filters-h', h);
  }}
  if(bar){{
    measure();
    if(window.ResizeObserver) new ResizeObserver(measure).observe(bar);
    else window.addEventListener('resize',measure);
  }}

  // Back to top. Hidden until there is something to go back up from, and it returns
  // focus to the search box, because wanting the top of a 5,438-row table almost always
  // means wanting to search again.
  var top=document.getElementById('toTop');
  if(top){{
    // Same guard, same reason: assigning .hidden invalidates style even when the value
    // is unchanged, and this runs on every scroll event over a 270,000-element document.
    var hid=null;
    var onScroll=function(){{
      var h = window.scrollY < 500;
      if(h===hid) return;
      hid=h; top.hidden=h;
    }};
    window.addEventListener('scroll',onScroll,{{passive:true}});
    onScroll();
    top.addEventListener('click',function(ev){{
      ev.preventDefault();
      var reduce=!window.matchMedia
                 || window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      window.scrollTo({{top:0,behavior:reduce?'auto':'smooth'}});
      q.focus({{preventScroll:true}});
    }});
  }}

  // NO apply() here any more, and this was worth a measured 0.235 of CLS.
  //
  // It used to run on the last line so the rail and the pill counts were live from first
  // paint. With the filter index moved off the DOM it ran BEFORE that index arrived, when
  // every row's fields are empty, so it counted zero against every pill, shrank all of
  // them, and then grew them back when the fetch landed 3.8 seconds later. The whole
  // workspace below jumped. A trace put the shift on .pillgroup and .workspace at exactly
  // the moment the data arrives.
  //
  // The server already renders the correct unfiltered counts, so there is nothing for a
  // first-paint apply() to fix and the fetch handler calls it once the numbers can be
  // right.
}})();
</script>
</section>
"""


def similar_pages(en):
    """The myScheme pages a Union line resembles without being joined to them, as (label,
    page): a state's page (parse/registry.py pick()), or a national record a closer line
    holds (assign()'s "listed_as"). A state's record is not the Union scheme and a taken
    record is another line's, so the line keeps its own page; but the resemblance is
    evidence myScheme lists the scheme somewhere, so it must not be called unlisted."""
    out = []
    for k in ("budget", "outcome", "dbt"):
        d = en["detail"].get(k) or {}
        for field, label in (("state_page", "A state&rsquo;s page with a similar name"),
                             ("listed_as", "A myScheme page with a similar name")):
            if d.get(field) and (label, d[field]) not in out:
                out.append((label, d[field]))
    return out


def page_unlisted(en, status):
    """A scheme other government sources name and myScheme does not list.

    There are no documentation checks here because there is no myScheme record to check.
    That absence is the subject of the page, and it is stated as a fact about the portal
    rather than rendered as a failing score against the scheme.
    """
    rows = ""
    for k in ("budget", "outcome", "dbt"):
        d = en["detail"].get(k)
        if not d:
            continue
        bits = []
        if d.get("be_cr") is not None:
            bits.append(f'<b>&#8377;{d["be_cr"]:,.2f} cr</b> for {e(d.get("cycle") or "")}')
        if d.get("demand_no"):
            bits.append(f'Demand No. {e(d["demand_no"])}')
        if d.get("statement"):
            bits.append(f'Statement {e(d["statement"][-2:].upper())}')
        if d.get("outlay_cr") is not None:
            bits.append(f'outlay &#8377;{inr(d["outlay_cr"])} cr')
        if d.get("targets"):
            bits.append(f'{d["targets"]} published targets')
        if d.get("page"):
            bits.append(f'p.{d["page"]}')
        if d.get("classification"):
            bits.append(e(d["classification"]))
        if d.get("list"):
            bits.append(f'{e(d["list"])} list')
        why = d.get("merge_reason")
        rows += (f'<tr><td>{e(SOURCE_LABEL[k])}</td>'
                 f'<td>{" &middot; ".join(bits) or "named"}'
                 + (f'<div class="muted" style="margin-top:3px">listed there as '
                    f'&ldquo;{e(d.get("name") or "")}&rdquo;'
                    + (f' &middot; matched: {e(why)}' if why else "") + '</div>'
                    if d.get("name") and d.get("name") != en["name"] else "")
                 + '</td></tr>')

    near = similar_pages(en)
    chips = "".join(f'<span class="chip">{e(SOURCE_LABEL[k])}</span>' for k in en["sources"])
    chips += ("" if near else '<span class="chip flag">Not on myScheme</span>')
    listed = ("; a myScheme page has a similar name" if near
              else ", and not listed on myScheme")
    # A state's record is that state's and not the Union scheme, so it keeps its own page;
    # the similar name is only a rule's match, and some are plainly another scheme.
    ms_row = ("".join(f'<tr><td>{label}</td>'
                      f'<td><a href="/scheme/{e(p["slug"])}">{e(p["name"])}</a>'
                      f'<div class="muted" style="margin-top:3px">matched by rule, not read by '
                      f'hand: {e(p["merge_reason"])}</div></td><td class="ts"></td></tr>'
                      for label, p in near)
              or f"""<tr><td>myScheme record</td>
      <td><span class="nil">...</span> <span class="muted">no entry found in the
        {e(status.get('snapshot') or '')} snapshot, under a generous name match</span></td>
      <td class="ts">...</td></tr>""")
    sources_block = "" if not rows else f"""
<section class="sec">
  <h2>What each source says</h2>
  <div class="sec-note">Every figure below is from a government document, named and dated</div>
  <div class="tscroll"><table class="prov">{rows}</table></div>
</section>"""
    verdict = en.get("classified")
    return f"""
<div class="eyebrow">Route &middot; /scheme/{e(en["slug"])}</div>
<div class="shead">
  <h1>{e(en["name"])}</h1>
  <div class="full">Named by {len(en["sources"])} government source(s){listed}</div>
  <div class="chips">{chips}</div>
</div>

<div class="warnbox">
  <b>No documentation checks for this scheme</b>
  The nine checks measure what myScheme publishes about a scheme. There is no myScheme
  record here to measure, so this page shows none. A score of nought would read
  as a verdict on the scheme when it is a fact about the portal.
  {"This line is classified as a citizen-facing scheme rather than a budget head; the arithmetic is on /divergence." if verdict == "scheme" else "This line was classified as a budget head rather than a citizen-facing scheme, so its absence from a scheme portal may be correct." if verdict else ""}
</div>
{state_block_for(en)}
{audit_block(en.get("name"))}
{cag_block(en)}
{sources_block}

<section class="sec">
  <h2>What myScheme says</h2>
  <div class="tscroll"><table class="prov">{ms_row}</table></div>
</section>
"""


def watchlist_section(wl):
    """What happened to the schemes this register accused.

    /changes answered one question, what the portal changed about its own records, and it
    can only answer that once two snapshots exist. It said nothing at all about the
    register's own claims, which is the harder and more useful question: of the schemes
    named as funded and unlisted, has the portal started listing any of them?

    The answer today is none, and none is a real answer on the day the clock starts. The
    page says how long the clock has been running so a reader can tell a finding from a
    beginning.
    """
    if not wl or not wl.get("entries"):
        return ""
    total = wl.get("accused_total", 0)
    listed = wl.get("since_listed", 0)
    still = wl.get("still_absent", 0)
    gone = wl.get("no_longer_named", 0)
    withdrawn = wl.get("withdrawn", 0)
    first = wl.get("first_snapshot") or wl.get("snapshot")

    rows = ""
    what_of = {"listed": "myScheme now lists it",
               "no longer named at the bar": "the state's book no longer names it at the bar",
               "withdrawn": "withdrawn: this register's own error, corrected"}
    shown = [x for x in wl["entries"] if x.get("status") in what_of]

    def when_of(x):
        return x.get("listed_on") or x.get("left_the_books") or x.get("withdrawn_on") or ""
    shown.sort(key=lambda x: (when_of(x), x["name"]))
    for x in shown[:60]:
        when, what = when_of(x), what_of[x["status"]]
        rows += (f'<tr><td>{e(x.get("name") or "")}</td>'
                 f'<td>{e(x.get("state") or "")}</td>'
                 f'<td class="num">{e(str(x.get("first_named") or ""))}</td>'
                 f'<td class="num">{e(str(when))}</td>'
                 f'<td class="lg-why">{e(what)}</td></tr>')

    table = (f'''<div class="tscroll"><table id="wlt" aria-label="Named-absent schemes that have since changed">
    <thead><tr><th>Scheme</th><th>State</th><th class="num">Named absent</th>
      <th class="num">Changed</th><th>What changed</th></tr></thead>
    <tbody>{rows}</tbody></table></div>''' if rows else
      f'''<div class="empty"><span class="big">{NIL}</span>
      <b>Nothing has moved yet.</b><br>
      Every one of the {num(total)} is still funded by its state and still listed by no
      national portal. The first accusation was made on {e(str(first))}, so this is the
      beginning of the record rather than a finding about it.</div>''')

    return f'''
<section class="sec">
  <h2>What happened to the schemes this register named</h2>
  <div class="sec-note">{num(total)} accusations on record since {e(str(first))} &middot;
    re-checked against myScheme every cycle</div>
  <p class="standfirst">The page above asks what the portal changed about its own records.
  This asks the question only this repository can: of the schemes it named as funded and
  unlisted, has the portal begun listing any of them?</p>

  <div class="census">
    <div class="cell"><div class="k">Named as unlisted</div><div class="v">{num(total)}</div>
      <div class="n">since {e(str(first))}</div></div>
    <div class="cell"><div class="k">Still unlisted</div><div class="v">{num(still)}</div>
      <div class="n">as of this snapshot</div></div>
    <div class="cell"><div class="k">Since listed</div><div class="v">{num(listed)}</div>
      <div class="n">myScheme carries it now</div></div>
    <div class="cell"><div class="k">No longer named</div><div class="v">{num(gone)}</div>
      <div class="n">left the state&rsquo;s book</div></div>
    <div class="cell"><div class="k">Withdrawn</div><div class="v">{num(withdrawn)}</div>
      <div class="n">this register&rsquo;s error, corrected</div></div>
  </div>

  {table}

  <div class="warnbox">
    <b>Two dates, and no claim about what connects them</b>
    When a scheme moves from unlisted to listed, this page records two dates: the date this
    register named it, and the date the portal began to list it. <b>The two dates do not show
    that one event caused the other.</b> The portal gives no reason when it adds a record,
    and this register cannot see one. To infer a cause from two dates is the error this
    register documents in others. The dates are the finding. Others can research what
    connects them.
    <p style="margin:8px 0 0">The fourth number stays apart from the third on purpose. A
    scheme can leave this list for four reasons: the portal listed it, the state stopped
    funding it, the state renamed it, or a classifier signal moved. Only the first is a
    portal catching up. To count the others with it would flatter this register and mislead
    its readers.</p>
  </div>
</section>
'''


def day(iso):
    """2026-08-30 as 30 August 2026."""
    try:
        d = datetime.strptime(str(iso), "%Y-%m-%d")
    except ValueError:
        return str(iso or "")
    return f"{d.day} {d.strftime('%B %Y')}"


def delta_rows(items, kind, href):
    """One row per record that differs: its name, and each field from before to after."""
    out = ""
    for it in items:
        deltas = "".join(
            f'<div class="delta"><span class="dfield">{e(d["field"])}</span>'
            f'<span class="dold">{e(d["from"]) if d["from"] else "not set"}</span>'
            f'<span class="dnew">{e(d["to"]) if d["to"] else "not set"}</span></div>'
            for d in it.get("changes", []))
        out += (f'<div class="ch"><div class="ctype {kind}">{e(kind)}</div>'
                f'<div><a class="chname" href="{e(href(it))}">'
                f'{e(it.get("name") or it.get("title") or it.get("slug"))}</a>{deltas}</div></div>')
    return out


def myscheme_changes(ch):
    """myScheme, snapshot against snapshot. A month with no change is said in words."""
    if not ch.get("comparable"):
        return f"""
<section class="sec">
  <h2>myScheme</h2>
  <div class="empty"><span class="big">{NIL}</span>
  <b>{ch.get("snapshots_held", 0)} snapshot held.</b><br>
  A comparison needs two snapshots, and nobody can collect last month&rsquo;s afterwards.
  myScheme keeps no versions, and the Wayback Machine does not save API answers.</div>
</section>"""

    quiet = ch.get("quiet_since")
    if quiet and quiet != ch["newer"] and not (ch["added_total"] or ch["removed_total"]
                                               or ch["changed_total"]):
        held = [s for s in ch.get("snapshots", []) if s >= quiet]
        return f"""
<section class="sec">
  <h2>myScheme</h2>
  <div class="sec-note">{len(held)} snapshots compared &middot; {e(day(quiet))} to
    {e(day(ch["newer"]))}</div>
  <div class="empty"><span class="big">0</span>
  <b>myScheme has not changed since {e(day(quiet))}.</b><br>
  The {len(held)} snapshots from {e(day(quiet))} to {e(day(ch["newer"]))} hold the same
  {num(ch.get("records"))} records. No record was added or removed, and no field changed.
  Each snapshot is a new download of every record, so this result comes from the portal
  and not from a cache.</div>
</section>"""

    byf = "".join(f'<tr><td>{e(k)}</td><td class="num">{v:,}</td></tr>'
                  for k, v in (ch.get("by_field") or {}).items())
    href = lambda it: f'scheme/{it["slug"]}'  # noqa: E731
    return f"""
<section class="sec">
  <h2>myScheme</h2>
  <div class="sec-note">{e(day(ch["older"]))} to {e(day(ch["newer"]))}</div>
  <div class="census">
    <div class="cell"><div class="k">Schemes added</div><div class="v">{ch["added_total"]:,}</div>
      <div class="n">not in the previous snapshot</div></div>
    <div class="cell"><div class="k">Schemes removed</div><div class="v">{ch["removed_total"]:,}</div>
      <div class="n">in the previous snapshot only</div></div>
    <div class="cell"><div class="k">Records edited</div><div class="v">{ch["changed_total"]:,}</div>
      <div class="n">same scheme, a field differs</div></div>
  </div>
  <div class="tscroll"><table>
    <thead><tr><th>Field</th><th class="num">Records</th></tr></thead>
    <tbody>{byf or '<tr><td colspan="2" class="muted">none</td></tr>'}</tbody>
  </table></div>
  {delta_rows(ch.get("changed", []), "edited", href)}
  {delta_rows(ch.get("added", []), "added", href)}
  {delta_rows(ch.get("removed", []), "removed", href)}
</section>"""


def cag_changes(c):
    """The CAG's catalogue of audit reports, crawl against crawl."""
    if not c or not c.get("comparable"):
        return ""
    added, removed, edited = c.get("added") or [], c.get("removed") or [], c.get("edited") or []
    tests = sum(1 for r in added if re.fullmatch(r"\s*test(ing)?( report)?\s*", r.get("title") or "", re.I))

    def table(rows, label):
        body = "".join(
            f'<tr><td><a href="{e(r.get("detail_url"))}" rel="noopener">{e((r.get("title") or "")[:220])}</a></td>'
            f'<td>{e(r.get("government") or "")}</td>'
            f'<td class="nowrap">{e(r.get("tabled") or "")}</td></tr>' for r in rows)
        return (f'<h3>{label}</h3><div class="tscroll"><table>'
                '<thead><tr><th>Report</th><th>Government</th><th>Tabled</th></tr></thead>'
                f'<tbody>{body}</tbody></table></div>') if rows else ""

    return f"""
<section class="sec" id="cag">
  <h2>The CAG&rsquo;s catalogue of audit reports</h2>
  <div class="sec-note">{e(day(c["older"]))} to {e(day(c["newer"]))} &middot; both crawls
    match the total that the CAG&rsquo;s site prints</div>
  <div class="census">
    <div class="cell"><div class="k">Reports</div><div class="v">{num(c["reports_after"])}</div>
      <div class="n">was {num(c["reports_before"])}</div></div>
    <div class="cell"><div class="k">Removed</div><div class="v">{len(removed):,}</div>
      <div class="n">listed before, not now</div></div>
    <div class="cell"><div class="k">Added</div><div class="v">{len(added):,}</div>
      <div class="n">listed now, not before</div></div>
    <div class="cell"><div class="k">Edited</div><div class="v">{len(edited):,}</div>
      <div class="n">title, date, type or sector</div></div>
  </div>
  <p class="standfirst" style="margin-top:14px">The CAG does not say why a report leaves its index. A removed report
  can still exist on cag.gov.in under its old address.{
  f" {word(tests)} of the added entries have the title &ldquo;test&rdquo;, &ldquo;testing&rdquo; "
  f"or &ldquo;test report&rdquo;. They are on the CAG&rsquo;s live index, so this page lists them."
  if tests else ""}</p>
  {table(removed, "Removed")}
  {table(added, "Added")}
  {f"<h3>Edited</h3>{delta_rows(edited, 'edited', lambda it: it.get('detail_url') or '')}" if edited else ""}
  <div class="sec-note">This page does not count PDF addresses as changes. In this period
    the CAG moved {num(c.get("pdf_host_moved"))} PDFs to a different host, but the reports
    did not change. Each report on <a href="/audit">/audit</a> links to its CAG page, and
    that page links to the current file.</div>
</section>"""


def dbt_changes(d):
    """DBT Bharat's count of schemes per state, snapshot against snapshot."""
    if not d or not d.get("comparable"):
        return ""

    def change(r):
        return "" if r["from"] is None or r["to"] is None else f'{r["to"] - r["from"]:+,}'
    rows = "".join(
        f'<tr><td>{e(r["state"])}</td><td class="num">{num(r["from"])}</td>'
        f'<td class="num">{num(r["to"])}</td><td class="num">{change(r)}</td></tr>'
        for r in sorted(d.get("states") or [],
                        key=lambda r: -abs((r["to"] or 0) - (r["from"] or 0))))
    return f"""
<section class="sec" id="dbt">
  <h2>DBT Bharat&rsquo;s count of state schemes</h2>
  <div class="sec-note">{e(day(d["older"]))} to {e(day(d["newer"]))} &middot;
    {num(d["total_before"])} to {num(d["total_after"])} schemes across all states</div>
  <div class="tscroll"><table>
    <thead><tr><th>State or UT</th><th class="num">Before</th><th class="num">After</th>
      <th class="num">Change</th></tr></thead>
    <tbody>{rows or '<tr><td colspan="4" class="muted">No state&rsquo;s count changed.</td></tr>'}</tbody>
  </table></div>
  <div class="sec-note">A DBT count shows how many schemes a state has put on the DBT
    platform. It does not show how many schemes the state runs. DBT Bharat publishes only the
    count, so this page cannot name the schemes behind a change.</div>
</section>"""


def page_changes(ch, wl=None):
    """What differs between two snapshots of each source.

    Never the repository's own history. This page once rendered `git log` over data/, so
    with one snapshot collected it listed this project's commit subjects under the heading
    "What the government changed without saying". A page about government has to be built
    from government bytes.

    It covered myScheme alone until October 2026. myScheme did not change from 30 August,
    so the page showed three zeros while the CAG removed 63 reports from its index and
    DBT Bharat's count moved in 19 states.
    """
    ch = ch or {}
    return f"""
<div class="eyebrow">Route &middot; /changes</div>
<h1 class="pagetitle">What changed in the sources since the last snapshot</h1>
<p class="standfirst">Each month this register downloads every source again and compares
the new copy with the last one. Each row on this page is a difference between two archived
copies. The page records what changed. It does not say why.</p>

{myscheme_changes(ch)}
{cag_changes(ch.get("cag"))}
{dbt_changes(ch.get("dbt"))}
{watchlist_section(wl)}

<div class="warnbox"><b>How to check this page</b>
Every row comes from two archived copies of a source, and anyone can compare them in this
repository. A snapshot that fails its completeness check is kept but marked INCOMPLETE, and
this page does not compare against it. One missing page of results would otherwise show
here as dozens of removed schemes.</div>
"""


# A scheme's launch date exists: it is in the gazette notification or the government
# order that created it. So "no start date recorded" is a weak claim that sounds like the
# fact is unknowable. The real claim is narrower and much stronger: the portal a citizen
# actually visits does not tell them, even though the government can point at the
# notification and say it was published. These labels are about the portal.
CHECK_LABEL = {
    "eligibility_documented":     "Eligibility published here",
    "benefit_quantified":         "Benefit amount published here",
    "description_substantive":    "Description more than a name",
    "implementing_agency_named":  "Implementing agency published here",
    "application_path_published": "How to apply published here",
    "start_date_recorded":        "Start date published here",
    "end_date_recorded":          "End date published here",
    "stored_urls_well_formed":    "Stored links well-formed",
    "not_expired_while_listed":   "Not expired while still listed",
}


# Filled in by build() from data/cag/audited.json. A module attribute rather than a
# parameter threaded through two page builders, matching how shell.status is already
# carried; the scheme pages are generated in one loop and nothing else reads it.
AUDITED = {}


def audit_block(name):
    """Reports the CAG has tabled on this scheme. Never what any of them found.

    That distinction is the whole scope of this register's use of the CAG: it records that
    an audit exists, on what, when, of what kind and where to read it. What an audit
    CONCLUDED is the CAG's to publish, and paraphrasing a conclusion here would be this
    project doing the one thing it tells every source not to do.
    """
    rows = AUDITED.get(name or "")
    if not rows:
        return ""
    body = "".join(
        f'<tr><td>{e(r["title"][:260])}</td>'
        f'<td class="nowrap">{e(r.get("audit_type") or "")}</td>'
        f'<td class="nowrap">{e(r.get("government") or "")}</td>'
        f'<td class="nowrap">{e(r.get("tabled") or "")}</td>'
        f'<td><a href="{e(r["detail_url"])}" rel="noopener">CAG</a></td></tr>'
        for r in rows)
    return f"""
<section class="sec">
  <h2>The CAG has audited this</h2>
  <div class="sec-note">{num(len(rows))} report{"" if len(rows) == 1 else "s"} tabled
    &middot; Comptroller and Auditor General of India</div>
  <div class="tscroll"><table id="audsch">
    <thead><tr><th>Report</th><th>Kind</th><th>Government</th><th>Tabled</th>
      <th>Read it</th></tr></thead>
    <tbody>{body}</tbody>
  </table></div>
  <div class="warnbox">
    <b>That a report exists, and nothing about what it found</b>
    This register records which schemes have been audited, which the CAG does not publish
    as a list. It does not read, quote or summarise an audit&rsquo;s conclusions: those are
    the CAG&rsquo;s to publish and the reports are linked above. The match is on the
    report&rsquo;s subject at high similarity and every one was read by a model (Claude); the rules that
    were tried and rejected are named on <a href="/audit">/audit</a>.
  </div>
</section>"""


# Filled in by build(): every page's slug by entry name, for links between schemes, and the
# CAG drafts that name an entry as their successor or parent, for the link back.
SLUG = {}
CAG_LINKS = collections.defaultdict(list)

CAG_FIELD = {"start": "Began", "end": "Ended", "renamed": "Renamed", "subsumed": "Merged into",
             "parent": "Part of", "type": "Type", "funding": "Funding", "agency": "Implemented by",
             "outlay": "Outlay", "coverage": "Coverage", "benefit": "Benefit",
             "eligibility": "Eligibility"}
CAG_HEAD = {"predecessor_of": "{}, replaced by this", "part_of": "{}, a programme within this",
            "components": "{}, of which this is a part"}


def scheme_link(name):
    sl = SLUG.get(name)
    return f'<a href="/scheme/{e(sl)}">{e(name)}</a>' if sl else e(name)


def cag_block(entry):
    """What the CAG's reports record about how a scheme was set up: when it began or ended,
    what it became, its type, funding, agency, outlay, coverage, benefit and eligibility.
    Never what an audit found (PLAN.md §1). Each fact is cited to the report's printed page,
    which is checked by a model (Claude); facts about a predecessor or a programme within the scheme are
    headed by that scheme's own name, because a predecessor's start date is not this one's.
    """
    c = entry.get("detail", {}).get("cag") or {}
    back = CAG_LINKS.get(entry.get("name"), [])
    if not c.get("facts") and not back:
        return ""
    groups = collections.defaultdict(list)
    for f in c.get("facts", []):
        r = f.get("relation", "same")
        groups[(r != "same", r, f["as_named"] if r != "same" else "")].append(f)
    rows = ""
    for (_, r, named), fs in sorted(groups.items()):
        if r != "same":
            basis = fs[0].get("basis")
            rows += (f'<tr><th colspan="3">{e(CAG_HEAD.get(r, "{}").format(named))}'
                     + (f' <span class="muted">&middot; {e(basis)}</span>' if basis else "")
                     + '</th></tr>')
        order = list(CAG_FIELD)
        for f in sorted(fs, key=lambda f: (order.index(f["field"]) if f["field"] in order else 99,
                                           f["as_named"], f["value"])):
            notes = []
            if r == "same" and f["as_named"] != entry.get("name"):
                notes.append(f'named in the report &ldquo;{e(f["as_named"])}&rdquo;')
            if f.get("host"):
                notes.append(f'under {e(f["host"])}')
            if f.get("compared") == "differs":
                notes.append("the register&rsquo;s sources differ: " + e(f.get("other") or "")
                             + (f' ({e(f["note"])})' if f.get("note") else ""))
            rows += (f'<tr><td class="nowrap">{e(CAG_FIELD.get(f["field"], f["field"]))}</td>'
                     f'<td>{e(f["value"])}'
                     + "".join(f'<div class="muted" style="margin-top:3px">{n}</div>' for n in notes)
                     + f'</td><td class="muted">{e(f["citation"])}</td></tr>')
    links = [f'{lab}: {", ".join(scheme_link(t) for t in c[k])}'
             for k, lab in (("replaced_by", "Replaced by"), ("part_of", "Part of")) if c.get(k)]
    links += [f'{"Replaced" if k == "replaced_by" else "Includes"}: {scheme_link(n)}'
              for n, k in back]
    if c.get("note"):
        links.append(e(c["note"]))
    return f"""
<section class="sec">
  <h2>What the CAG&rsquo;s reports record</h2>
  <div class="sec-note">How the scheme was set up, as the Comptroller and Auditor General&rsquo;s
    reports state it, cited to the printed page. Never what an audit found.</div>
  {"".join(f'<p>{x}</p>' for x in links)}
  {f'<div class="tscroll"><table class="prov">{rows}</table></div>' if rows else ""}
</section>"""


def state_block_for(entry):
    """What a state's own budget publishes about a scheme, for pages that have no
    myScheme record to show. Used by both page builders: a state scheme reaches
    page_unlisted because it has no checks, and that is exactly the page that most needs
    this block."""
    st = (entry or {}).get("state_source")
    if not st:
        return ""
    bits = []
    if st.get("code"):
        bits.append(f'<tr><td>Scheme code</td><td><code>{e(st["code"])}</code></td>'
                    f'<td class="muted">the state&rsquo;s own identifier</td></tr>')
    if st.get("heads"):
        bits.append(f'<tr><td>Head of account</td><td><code>'
                    f'{e(", ".join(str(h) for h in st["heads"][:4]))}</code></td>'
                    f'<td class="muted">where the money is voted</td></tr>')
    if st.get("sector"):
        bits.append(f'<tr><td>Sector</td><td>{e(st["sector"])}</td>'
                    f'<td class="muted">as the state files it</td></tr>')
    if st.get("books"):
        bits.append(f'<tr><td>Named in</td><td>{e(", ".join(st["books"]))}</td>'
                    f'<td class="muted">which of the state&rsquo;s books list it</td></tr>')
    if st.get("name_latin"):
        bits.insert(0, f'<tr><td>Romanised</td><td>{e(st["name_latin"])}</td>'
                       f'<td class="muted">derived by transliteration, not translation: '
                       f'a change of script that makes no claim about meaning</td></tr>')
    why = "; ".join(w for _, w in (st.get("evidence") or [])[:3])
    if st.get("unclassified"):
        # No classifier has run on this state, so there is no score and no verdict, and
        # the page must not imply either. What the row asserts is the whole of what can
        # be asserted: the state's budget names this, at the level the state files
        # schemes. The caveat is the state parser's own words, not a paraphrase.
        judged = f"""
<b>This is a budget line the state names, and nothing here calls it a scheme</b>
No classifier has been built for {e(st["state"])} yet, so this register makes the
weaker of its two claims about this row: {e(st["state"])}&rsquo;s own budget names it,
at the level that state files schemes at. It does not say the row is a scheme a citizen
can apply to, and it does not appear among the schemes named as hidden on
/divergence. Naming a directorate as a hidden scheme would be a false accusation and
that bar is not this one.
{'<p style="margin:8px 0 0">' + e(st["caveat"]) + '</p>' if st.get("caveat") else ''}"""
    else:
        strength = ("It also clears the higher bar this register uses before saying a "
                    "scheme is hidden from citizens, and it is named on /divergence."
                    if st.get("publishable") else
                    "It does NOT clear the higher bar this register uses before saying a "
                    "scheme is hidden from citizens, so it is listed here and not named "
                    "there. Listing a budget head as a scheme is an annoyance; naming one "
                    "as hidden would be a false accusation, and the two are not the same "
                    "claim.")
        judged = f"""
<b>How this was judged a scheme rather than a budget head</b>
A state budget book lists colleges, directorates and building heads beside schemes.
This row scored {st.get("score")} on published signals: {e(why) or "see the data"}.
{strength}"""
    state_block = f"""
<section class="sec">
  <h2>What {e(st["state"])} publishes about this</h2>
  <div class="sec-note">From the state&rsquo;s own budget books &middot; myScheme has no
    record of it</div>
  {'<p class="prose">' + e(st["purpose"]) + '</p>' if st.get("purpose") else ''}
  <div class="tscroll"><table class="prov">{''.join(bits)}</table></div>
  <div class="warnbox">{judged}
  </div>
</section>"""
    return state_block


def page_scheme(s, status, enrich=None, entry=None):
    checks = "".join(
        f'<div class="chk"><span class="mark {"p" if c["ok"] else "f"}">'
        f'{"&#10003;" if c["ok"] else "&#10007;"}</span>'
        f'<div>{e(CHECK_LABEL.get(c["id"], c["id"].replace("_", " ").capitalize()))}'
        f'<span class="why">{e(c["detail"])}</span></div></div>'
        for c in s["checks"])
    segs = "".join(f'<span class="seg {"p" if c["ok"] else "f"}"></span>' for c in s["checks"])

    chips = ""
    # Where it applies, named. The level alone ("State/ UT") is the one fact a reader
    # already knows from having found the scheme; the state is the one they want.
    places = where_full(s)
    if places:
        chips += f'<span class="chip place">{e(places)}</span>'
    for bnf in (s.get("beneficiaries") or [])[:4]:
        chips += f'<span class="chip">{e(bnf)}</span>'
    if s.get("level"):
        chips += f'<span class="chip">{e(s["level"])}</span>'
    if s.get("type"):
        chips += f'<span class="chip">{e(s["type"])}</span>'
    if s.get("ministry"):
        chips += f'<span class="chip">{e(s["ministry"])}</span>'
    chips += (f'<span class="chip live">Open since {e(s["open_date"])}</span>'
              if s.get("open_date") else '<span class="chip flag">No start date</span>')

    bad = ""
    if s.get("bad_urls"):
        bad = '<div class="warnbox"><b>Malformed URL in a stored field</b>' + "".join(
            f'<div style="margin-top:6px"><code>{e(u["url"][:110])}</code><br>'
            f'<span class="muted">{e(u["field"])} field: {e(u["why"])}</span></div>'
            for u in s["bad_urls"][:4]) + "</div>"

    def prov(field, value, source):
        v = e(value) if value else '<span class="nil">...</span>'
        return f'<tr><td>{e(field)}</td><td>{v}</td><td class="ts">{e(source)}</td></tr>'

    snap = status.get("snapshot", "")
    rep_title = urllib.parse.quote(f"Missing or wrong: {s.get('name') or s['slug']}"[:90])

    # What the scheme actually is. The register was reporting how completely a record
    # was documented without ever showing the documentation, which made every page a
    # verdict with no subject.
    def block(title, body_md, note="", limit=6000):
        h = md(body_md, limit)
        if not h:
            return ""
        return (f'<section class="sec"><h2>{e(title)}</h2>'
                + (f'<div class="sec-note">{e(note)}</div>' if note else "")
                + f'<div class="prose">{h}</div></section>')

    srcs = (entry or {}).get("sources") or (["myscheme"] if s.get("slug") else [])
    chips_src = "".join(f'<span class="src {k}">{e(SOURCE_LABEL.get(k, k))}</span>'
                        for k in sorted(srcs)) or '<span class="nil">not stated</span>'

    about = "".join([
        block("What this is", s.get("brief")),
        block("In detail", s.get("detail_md")),
        block("Who qualifies", s.get("eligibility_md")),
        block("What you get", s.get("benefits_md")),
        block("Who is excluded", s.get("exclusions_md")),
        block("Documents required", s.get("documents_md"), limit=None),
    ])
    if about:
        about = ('<div class="sec-note" style="margin-top:26px">myScheme&rsquo;s own '
                 'wording, reproduced in full. Where it is thin, that is the finding, and '
                 'the completeness checks are below.</div>' + about)

    state_block = (state_block_for(entry) + audit_block((entry or {}).get("name") or s.get("name"))
                   + cag_block(entry or {}))

    # Found elsewhere. Deliberately separate from the checks above and never counted in
    # them: this is what a *different* government document says, not what this portal
    # publishes. Showing both together is the point — it turns "the portal omits this"
    # from a shrug into evidence that the omission was avoidable.
    found_block = ""
    ob = (enrich or {}).get("outcome", {}).get(s["slug"])
    targets_html = ""
    if ob:
        def rows(items, kind):
            return "".join(
                f'<tr><td>{e(kind)} {e(i["ref"])}</td>'
                f'<td>{e(i["indicator"])}</td>'
                f'<td class="num"><b>{i["target"]:,.2f}</b></td></tr>'
                if isinstance(i.get("target"), (int, float)) else
                f'<tr><td>{e(kind)} {e(i["ref"])}</td><td>{e(i["indicator"])}</td>'
                f'<td class="num"><span class="nil">...</span></td></tr>'
                for i in items)
        body = rows(ob.get("outputs", []), "output") + rows(ob.get("outcomes", []), "outcome")
        targets_html = f"""
  <h3 style="font-size:17px;margin:26px 0 4px">What it promises to deliver this year</h3>
  <div class="sec-note">{e(ob.get('source') or '')} &middot; matched at
    {ob.get('match_score')} ({e(ob.get('confidence') or '')})</div>
  <div class="tscroll"><table>
    <thead><tr><th>Indicator</th><th>Measure</th><th class="num">Target {e(ob.get('cycle') or '')}</th></tr></thead>
    <tbody>{body}</tbody>
  </table></div>
  <div class="sec-note" style="margin-top:8px">Indicator wording is the first line of a
    wrapped cell in the source PDF; target values are complete. The framework carries
    targets and <b>no achieved-versus-promised column</b>, for this scheme or any
    other.</div>"""

    # The register's join (parse/registry.py), the one the index, the CSV and the absence
    # claims read. A second matcher here once showed PMAY-U the 2.0 line's Rs 3,000 cr while
    # the index showed PMAY-Urban's Rs 18,625 cr.
    b = ((entry or {}).get("detail") or {}).get("budget")
    if b or ob:
        amt = (b or {}).get("be_cr")
        amt_s = (f"&#8377;{inr(amt)} cr" if isinstance(amt, (int, float))
                 else '<span class="nil">...</span>')
        stmt = (b or {}).get("statement") or ""
        kind = {"stat4a": "Centrally Sponsored", "stat4b": "Central Sector"}.get(stmt, "")
        line = (b or {}).get("name") or ""
        why = (b or {}).get("merge_reason")
        money_row = f"""
    <tr><td>Budget allocation</td>
      <td><b>{amt_s}</b> for {e((b or {}).get('cycle') or '')}
        <div class="muted" style="margin-top:3px">{e(kind)}
          &middot; Demand No. {e((b or {}).get('demand_no'))}
          &middot; budget line &ldquo;{e(line)}&rdquo;{f' &middot; matched: {e(why)}' if why else ''}</div></td>
      <td class="ts">Union Budget, Expenditure Profile Statement {e(stmt[-2:].upper())}</td></tr>""" if b else ""
        found_block = f"""
<section class="sec">
  <h2>Found elsewhere in government</h2>
  <div class="sec-note">Not published on myScheme &middot; carried from another
    government source, with the join score shown so it can be disputed</div>
  <div class="tscroll"><table class="prov">{money_row}</table></div>
  {targets_html}
  <div class="warnbox"><b>Why this is here and not above</b>
    myScheme publishes no budget figure for any scheme. This one comes from the Union
    Budget Expenditure Profile and is joined by name, so it is shown apart from the
    checks and never counted in them. A scheme&rsquo;s launch date, likewise, exists in
    its gazette notification whether or not the portal repeats it. The checks
    above ask only whether <em>this portal</em> tells a citizen, which is a different
    and narrower question.</div>
</section>"""

    return f"""
<div class="eyebrow">Route &middot; /scheme/{e(s["slug"])}</div>
<div class="shead">
  <h1>{e(s["short"] or s["name"])}</h1>
  <div class="full">{e(s["name"])}</div>
  <div class="chips">{chips}</div>
</div>

{about}
{state_block}
{found_block}

<!--
  The audit sits BELOW the substance, which is a reversal.

  This page used to open with nine documentation checks and put "an amount of Rs 6,000 per
  year in three instalments" thirty lines further down. That order suited one reader, the
  one auditing the portal, and it is not the only reader. A citizen wants to know what a
  scheme offers, and someone at a non-profit or a think tank wants a reckoner across the
  schemes they do not already work on. Both of those want the benefit, the eligibility and
  the exclusions first. The completeness score is information about the RECORD, and a
  reader who wants it will scroll; a reader who wants to know what the scheme gives them
  should not have to.
-->
<div class="listedby">
  <span class="lbl">Listed by</span> {chips_src}
</div>

<div class="meter">
  <div class="meter-top">
    <div>
      <div class="lbl">Documentation completeness</div>
      <div class="score"><b>{s["passed"]}</b> of {s["total"]} checks passed</div>
      <div class="bar">{segs}</div>
    </div>
    <div class="lbl" style="text-align:right;line-height:1.7">
      Checks are about the record,<br>not about the scheme.
    </div>
  </div>
  <div class="checks">{checks}</div>
</div>
{bad}

<div class="report">
  <b>Something missing or wrong on this page?</b>
  This register only knows what four government sources publish. If you know where the
  real figure lives, a link to the notification or order is what lets us publish it.
  <a href="{ISSUE_URL}?template=missing-figure.yml&title={rep_title}"
     target="_blank" rel="noopener">Tell us on GitHub</a>
</div>

<section class="sec">
  <h2>Provenance</h2>
  <div class="sec-note">Every field above, and where it came from</div>
  <div class="tscroll"><table class="prov">
    {prov("schemeName", s["name"], f"myScheme · {snap}")}
    {prov("schemeOpenDate", s.get("open_date"), f"myScheme · {snap}" if s.get("open_date") else "not published at source")}
    {prov("schemeCloseDate", s.get("close_date"), f"myScheme · {snap}" if s.get("close_date") else "not published at source")}
    {prov("nodalMinistryName", s.get("ministry"), f"myScheme · {snap}")}
    {prov("dbtScheme", str(s.get("dbt")) if s.get("dbt") is not None else None, f"myScheme · {snap}")}
    {prov("achievement data", None, "no source publishes this for any central scheme")}
  </table></div>
</section>
"""


# --------------------------------------------------------------------- git log

# --------------------------------------------------------------------- build

API_FIELDS = ["id", "name", "level", "states", "sector", "ministry", "audience", "beneficiaries",
              "budget_cr", "sources", "on_myscheme", "checks_passed", "checks_total", "gaps",
              "brief", "url", "documents_required"]


def export_record(en):
    """One scheme as the downloads publish it: the CSV's columns, and the API's."""
    ck = en.get("checks") or {}
    st = en.get("state")
    return {
        "id": en.get("slug"), "name": en.get("name"), "level": en.get("level") or "",
        "where": where_full(en),
        "states": [x for x in (st if isinstance(st, list) else [st] if st else []) if x and x != "All"],
        "sector": en.get("category") or "", "ministry": en.get("org") or "",
        "audience": en.get("audience") or "", "beneficiaries": list(en.get("beneficiaries") or []),
        "budget_cr": en.get("be_cr"), "sources": list(en.get("sources") or []),
        "on_myscheme": bool(en.get("on_myscheme")),
        "on_myscheme_csv": "yes" if en.get("on_myscheme") else "similar page" if similar_pages(en) else "no",
        "checks_passed": ck.get("passed"), "checks_total": ck.get("total"),
        "gaps": [c["id"] for c in ck.get("checks") or [] if not c.get("ok")],
        "brief": ck.get("brief") or "",
        "documents_required": ck.get("documents_md"),
        "url": SITE_BASE + "/" + (en["href"] if en.get("href") else "scheme/" + str(en["slug"])),
    }


@functools.lru_cache(maxsize=None)
def _release():
    """tools/release.py, which owns the release code and publishing; loaded once."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("release", os.path.join(ROOT, "tools", "release.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def api_document(records, checks, status):
    """api/schemes.json: the release it belongs to, the check labels, and one row per scheme."""
    snap = status.get("snapshot")
    summary = (checks or {}).get("summary") or {}
    return {
        "meta": {
            "release": _release().release_code(snap) if snap else None,
            "snapshot": snap,
            "licence": "CC BY 4.0",
            "attribution": "The Schemes Register (github.com/urbanmorph/schemes)",
            "site": SITE_BASE,
            "myscheme_records": summary.get("schemes"),
            "check_labels": CHECK_LABEL,
            "by_check": summary.get("by_check") or {},
            "about": "id is the slug in the scheme's page URL; budget_cr is the 2026-27 allocation "
                      "in crore where a budget names one; gaps are the documentation checks its "
                      "myScheme record fails, keys of check_labels; documents_required is markdown, "
                      "empty where myScheme lists none and null where there is no list to read.",
        },
        "fields": API_FIELDS,
        "rows": [[x[f] for f in API_FIELDS] for x in records],
    }


def page_releases(index):
    """Every release, newest first, with what a citation needs."""
    rows = "".join(
        f'<tr id="{e(x["code"])}"><td><b>{e(x["code"])}</b></td><td>{e(x["snapshot"])}</td>'
        f'<td class="num">{x["rows"]:,}</td>'
        f'<td><a href="releases/{e(x["code"])}/schemes.csv">CSV</a> &middot; '
        f'<a href="releases/{e(x["code"])}/manifest.json">manifest</a> &middot; '
        f'<a href="releases/{e(x["code"])}/CHANGES.md">changes</a></td>'
        f'<td><code style="word-break:break-all">{e(x["sha256"])}</code></td></tr>'
        for x in index.get("releases") or [])
    latest = index.get("latest")
    cite = (f'<p>To cite this month&rsquo;s data: <i>The Schemes Register, release {e(latest)}</i>, '
            f'github.com/urbanmorph/schemes, CC BY 4.0. The SHA-256 beside it proves which file '
            'you used.</p>') if latest else ""
    return f"""<h1>Releases</h1>
<p class="lede">Each month&rsquo;s register as one CSV, under a code that is never reused and a
file that never changes once released: <code>schemes-register-</code><i>year</i><code>.</code><i>month</i>.
The live <a href="schemes.csv">schemes.csv</a> moves on every month; a release does not.</p>
{cite}
<div class="tscroll"><table aria-label="Every release">
<thead><tr><th>Code</th><th>Snapshot</th><th class="num">Schemes</th><th>Files</th><th>SHA-256 of the CSV</th></tr></thead>
<tbody>{rows}</tbody></table></div>
<p>The same list as data: <a href="releases/index.json">releases/index.json</a>. A scheme&rsquo;s id
is the slug in its page URL and stays the same while the scheme stays in the register.</p>
"""


def llms_txt(n, status):
    """The register described for a language model: what it is, how to read it, how to cite it."""
    snap = status.get("snapshot") or "unknown"
    code = _release().release_code(snap) if status.get("snapshot") else None
    rel = (f"- [This month's release]({SITE_BASE}/releases#{code}): `{code}`, the CSV with its "
           f"SHA-256 and a manifest. Every release: {SITE_BASE}/releases\n") if code else ""
    return f"""# The Schemes Register

> A monthly, machine-built register of {n:,} Indian government schemes, assembled from official
> sources (myScheme, DBT Bharat, the Union Budget and Outcome Budget, CAG audit reports and
> {word(len(STATE_OF)).lower()} state budget books), recording what each source publishes about a
> scheme and what it leaves out. Snapshot {snap}.

It describes the data about schemes, never whether a scheme works. "No end date published" is a
fact about a database field, not a judgement on the scheme. Labels that classify state budget
rows were read by Claude, an AI model, and no person has checked them. Rows read from a state's
budget book are heads that budget names; for a state with no classifier they make no claim to
be schemes.

## Read it

- [All schemes as CSV]({SITE_BASE}/schemes.csv): one row per scheme, with level, state, sector,
  ministry or department, audience, beneficiaries, 2026-27 allocation (crore), sources, whether
  myScheme lists it, documentation checks passed, and its page.
- [The same as JSON]({SITE_BASE}/api/schemes.json): rows as arrays under `fields`, plus the
  documents an applicant needs (`documents_required`, markdown, from myScheme), with the
  release code, the documentation check labels and how many records fail each.
- MCP server (read-only, streamable HTTP, no key): {SITE_BASE}/mcp
  Tools: `find_schemes` (by text, state, ministry, sector, beneficiary, level, on_myscheme),
  `get_scheme` (by id), `documentation_gaps` (what the myScheme records leave out),
  `list_values` (the exact spellings a filter accepts).
- No key for any of these. Please send a `User-Agent` that names your app (for example
  `my-app/1.0`). We don't store it, and we don't track who you are.
{rel}- Each scheme's page: {SITE_BASE}/scheme/<id>. The id is the slug; a scheme keeps it while
  it stays in the register.

## Key pages

- [Findings]({SITE_BASE}/findings): what the register has found.
- [What each state's budget names]({SITE_BASE}/states)
- [Where the sources disagree]({SITE_BASE}/divergence)
- [CAG audit reports]({SITE_BASE}/audit)
- [What changed this month]({SITE_BASE}/changes)

## Licence and citation

The derived data is CC BY 4.0; each source keeps its own terms. The code is MIT
(github.com/urbanmorph/schemes). Cite the release code and the attribution "The Schemes
Register (github.com/urbanmorph/schemes)".
"""


def build():
    status = load("status.json", {}) or {}
    shell.status = status
    census = load("data/myscheme/census.json", {})
    checks = load("data/checks.json", {})
    dbt = load("data/dbt/states.json", {})
    enrich = {"outcome": (load("data/enrichment/outcome.json", {}) or {}).get("schemes", {})}

    if os.path.isdir(OUT):
        shutil.rmtree(OUT)
    os.makedirs(os.path.join(OUT, "scheme"), exist_ok=True)
    shutil.copy(os.path.join(HERE, "theme.css"), os.path.join(OUT, "theme.css"))
    # The link-preview card. Generated once with PIL and committed rather than built here,
    # because the site otherwise needs nothing but the standard library and pdftotext, and
    # a card that carries no changing numbers does not need rebuilding every month.
    shutil.copy(os.path.join(HERE, "og.png"), os.path.join(OUT, "og.png"))
    # Google Search Console's ownership proof for the URL-prefix property, which is how the
    # ops dashboard reads search traffic. Delete it and the property unverifies quietly.
    # Pages redirects it to the extensionless path; Google follows that (irrational does too).
    shutil.copy(os.path.join(HERE, "google10baad30f7442a2a.html"),
                os.path.join(OUT, "google10baad30f7442a2a.html"))

    # Cloudflare Pages defaults every response to max-age=0, must-revalidate, so a reader
    # moving between scheme pages re-validates the stylesheet on every one. This register
    # changes once a month, so that default is three orders of magnitude too cautious.
    #
    # theme.css is safe to pin for a year because its URL already carries a content hash:
    # a changed stylesheet is a changed URL, so a stale copy can never be served. Pages are
    # revalidated but may be served stale for a minute while that happens, which is the
    # right trade for a monthly snapshot.
    with open(os.path.join(OUT, "_headers"), "w", encoding="utf-8") as fh:
        fh.write(
            # Cloudflare Pages MERGES rules rather than letting the most specific win, so
            # a Cache-Control on /* arrives alongside every specific one and the response
            # carries two contradictory values. Only /* sets the headers that are the same
            # everywhere; caching is set per path and never here.
            "/*\n"
            "  X-Content-Type-Options: nosniff\n"
            "  Referrer-Policy: strict-origin-when-cross-origin\n"
            "\n"
            # "/" and "/index.html" are different keys to Pages even though one serves the
            # other, so the root needs its own rule or it keeps the max-age=0 default. The
            # same is true of EVERY route, and writing them out by hand got it wrong the
            # moment the links went extensionless: /divergence.html had a rule and
            # /divergence, which is what the site actually links to and what a browser
            # requests, had none. Both routes were served max-age=0, must-revalidate. They
            # are generated from ROUTES now, in both spellings, so the two cannot drift.
            + "".join(
                f"{path}\n"
                "  Cache-Control: public, max-age=300, stale-while-revalidate=86400\n"
                "\n"
                for route, f in ROUTES
                for path in (("/", "/index.html") if f == "index.html"
                             else ("/" + f[:-5], "/" + f)))
            + "/theme.css\n"
            "  Cache-Control: public, max-age=31536000, immutable\n"
            "\n"
            "/og.png\n"
            "  Cache-Control: public, max-age=604800\n"
            "\n"
            "/rows.json\n"
            "  Cache-Control: public, max-age=300, stale-while-revalidate=86400\n"
            "\n"
            "/audit.json\n"
            "  Cache-Control: public, max-age=300, stale-while-revalidate=86400\n"
            "\n"
            "/scheme/*\n"
            "  Cache-Control: public, max-age=600, stale-while-revalidate=86400\n"
            "\n"
            "/state/*\n"
            "  Cache-Control: public, max-age=600, stale-while-revalidate=86400\n"
            "\n"
            # Cloudflare compresses by content type and text/csv is not on its list, so
            # this file shipped as 2.4 MB where it gzips to about 400 KB. Declaring it
            # text/plain puts it on the list; Content-Disposition keeps it a download
            # rather than a wall of text, and no CSV reader consults the content type.
            "/schemes.csv\n"
            "  Content-Type: text/plain; charset=utf-8\n"
            "  Content-Disposition: attachment; filename=\"schemes.csv\"\n"
            "  Cache-Control: public, max-age=3600, stale-while-revalidate=86400\n"
            "  Access-Control-Allow-Origin: *\n"
            "\n"
            "/sitemap.xml\n"
            "  Cache-Control: public, max-age=86400\n"
            "\n"
            # What the MCP server answers from, and a JSON form of the CSV for anyone else.
            "/api/*\n"
            "  Cache-Control: public, max-age=3600, stale-while-revalidate=86400\n"
            "  Access-Control-Allow-Origin: *\n"
            "\n"
            "/llms.txt\n"
            "  Content-Type: text/plain; charset=utf-8\n"
            "  Cache-Control: public, max-age=3600, stale-while-revalidate=86400\n"
            "\n"
            # A release never changes once cut (tools/release.py refuses to), so its files
            # can be cached for good. The index lists new ones and so is not immutable.
            "/releases\n"
            "  Cache-Control: public, max-age=300, stale-while-revalidate=86400\n"
            "\n"
            "/releases.html\n"
            "  Cache-Control: public, max-age=300, stale-while-revalidate=86400\n"
            "\n"
            "/releases/index.json\n"
            "  Cache-Control: public, max-age=3600, stale-while-revalidate=86400\n"
            "  Access-Control-Allow-Origin: *\n"
            "\n"
            "/releases/*/schemes.csv\n"
            "  Content-Type: text/plain; charset=utf-8\n"
            "  Cache-Control: public, max-age=31536000, immutable\n"
            "  Access-Control-Allow-Origin: *\n"
            "\n"
            "/releases/*/CHANGES.md\n"
            "  Content-Type: text/plain; charset=utf-8\n")

    def w(rel, s):
        with open(os.path.join(OUT, rel), "w", encoding="utf-8") as fh:
            fh.write(s)

    registry = load("data/registry.json", {})
    classification = load("data/classification.json", {})
    AUDITED.update((load("data/cag/audited.json", {}) or {}).get("schemes") or {})
    entries = unify(checks, registry, classification)
    # Values carry their evidence; the site wants the verdict. Keeping the evidence out of
    # the entry deliberately: a derived sector is a convenience for filtering and should not
    # look like something the government published, which is what a provenance row implies.
    sector_map = {k: v.get("sector") for k, v in
                  ((load("data/sector.json", {}) or {}).get("sectors") or {}).items()
                  if isinstance(v, dict) and v.get("sector")}
    entries += state_entries(load, [x["name"] for x in entries], sector_map)
    # Central entries with no myScheme record get theirs the same way, keyed on the name
    # because that is the only identity a budget-only line has.
    for en in entries:
        if not en.get("category") and not en.get("on_myscheme"):
            en["category"] = sector_map.get("registry|" + (en.get("name") or ""))
    # myScheme writes one of its own category labels as "Banking,Financial Services and
    # Insurance", with no space after the comma, and a browser treats the whole thing as one
    # 17-character word: in a sector column that wide it can only break mid-word, which
    # looks like this register's error rather than the portal's. A space after a comma is
    # whitespace normalisation, the same kind this file already does with runs of spaces,
    # and it changes no word.
    for en in entries:
        if en.get("category"):
            en["category"] = re.sub(r",(?=\S)", ", ", en["category"])
    disambiguate(entries)
    seen_slugs = set()
    for en in entries:                       # slugs must be unique or pages overwrite
        sl, i = en["slug"], 2
        while sl in seen_slugs:
            sl, i = f"{en['slug']}-{i}", i + 1
        en["slug"] = sl
        seen_slugs.add(sl)
    # After the slugs are final: built earlier, a name could point at a slug that the pass
    # above then renumbered.
    SLUG.update({en["name"]: en["slug"] for en in reversed(entries) if not en.get("href")})
    for en in entries:
        for k in ("replaced_by", "part_of"):
            for t in (en.get("detail", {}).get("cag") or {}).get(k, []):
                CAG_LINKS[t].append((en["name"], k))

    # A downloadable table, because half the audience does not want pages at all.
    #
    # Someone at a non-profit or a think tank wants a reckoner across the schemes they do
    # not already work on: what exists, who it is for, what it gives, what it costs, and
    # which government source says so. That is a spreadsheet, not 5,451 HTML pages, and
    # until now the site offered no way to get one. The derived data is CC BY 4.0 and this
    # is the form most of its readers can actually open.
    #
    # One row per scheme in the union registry, not per myScheme record, so the schemes no
    # citizen-facing portal lists are in the file too. Those are the rows a reckoner cannot
    # get anywhere else.
    import csv as _csv
    records = [export_record(en) for en in sorted(entries, key=lambda x: (x["name"] or "").lower())]
    with open(os.path.join(OUT, "schemes.csv"), "w", encoding="utf-8", newline="") as fh:
        wr = _csv.writer(fh)
        wr.writerow(["name", "slug", "level", "state", "sector", "ministry_or_department",
                     "audience", "beneficiaries", "budget_2026_27_cr", "sources",
                     "on_myscheme", "documentation_checks_passed",
                     "documentation_checks_total", "url"])
        for x in records:
            wr.writerow([
                x["name"], x["id"], x["level"], x["where"], x["sector"], x["ministry"],
                x["audience"], "; ".join(x["beneficiaries"]),
                x["budget_cr"] if x["budget_cr"] is not None else "",
                " ".join(x["sources"]), x["on_myscheme_csv"],
                "" if x["checks_passed"] is None else x["checks_passed"],
                "" if x["checks_total"] is None else x["checks_total"], x["url"],
            ])
    # The same rows as JSON, for the MCP server (functions/mcp.js) and anyone who would
    # rather not parse a CSV. Arrays, not objects, because 10,000 copies of every key name
    # doubled the file. It names the release it belongs to, so an answer can cite it.
    os.makedirs(os.path.join(OUT, "api"), exist_ok=True)
    w("api/schemes.json", json.dumps(api_document(records, checks, status),
                                     ensure_ascii=False, separators=(",", ":")))
    w("llms.txt", llms_txt(len(records), status))

    # The date of the data, not of the build. A page rebuilt from the same snapshot has not
    # changed, and saying otherwise is how a sitemap's dates come to be ignored.
    snap = status.get("snapshot") or datetime.now().strftime("%Y-%m-%d")
    home_desc = (f"{len(entries):,} Indian government schemes from four national sources and "
                 f"{word(len(STATE_OF)).lower()} state budget books, with what each source publishes and what it "
                 "leaves out.")
    # Dataset, so the register can be found where people look for data rather than pages
    # (Google Dataset Search reads exactly this). It describes the CSV, which is the form
    # of the register most of its readers can open.
    lm = load("data/lastmod.json", {}) or {}          # written by parse/changes.py
    last_changed, snaps, lastmod = lm.get("last_changed") or {}, lm.get("snapshots") or [snap], {}
    home_ld = [
        {"@context": "https://schema.org", "@type": "WebSite",
         "name": "The Schemes Register", "url": SITE_BASE + "/"},
        {"@context": "https://schema.org", "@type": "Dataset",
         "name": "The Schemes Register: Indian government schemes and what their sources leave out",
         "description": home_desc + " Assembled monthly from official sources: myScheme, "
                        "DBT Bharat, the Union Budget and Outcome Budget, and state budget books.",
         "url": SITE_BASE + "/",
         "sameAs": "https://github.com/urbanmorph/schemes",
         "license": "https://creativecommons.org/licenses/by/4.0/",
         "isAccessibleForFree": True,
         "creator": {"@type": "Organization", "name": "Urban Morph",
                     "url": "https://github.com/urbanmorph"},
         "keywords": ["Indian government schemes", "welfare schemes", "myScheme",
                      "DBT Bharat", "Union Budget", "state budgets", "open data"],
         "spatialCoverage": {"@type": "Place", "name": "India"},
         "temporalCoverage": f"{snaps[0]}/{snaps[-1]}",
         "dateModified": snap,
         "distribution": [{"@type": "DataDownload", "encodingFormat": "text/csv",
                           "contentUrl": SITE_BASE + "/schemes.csv"}]},
    ]
    w("index.html", shell(
        "Indian government schemes, and what each source leaves out", "/",
        page_index(entries),
        desc=home_desc, canon=SITE_BASE + "/", ld=home_ld))
    w("findings.html", shell(
        "Findings", "/findings", page_findings(census, checks, dbt, entries),
        desc=("What the register has found in India's scheme data: how many schemes only "
              "one source names, what state budgets fund that no portal lists, and which "
              "states publish budgets no machine can read."),
        canon=SITE_BASE + "/findings"))
    # Every row the table can show, as data. This replaced filters.json, which carried the
    # filter fields for rows whose display fields were in the HTML: two payloads describing
    # the same 23,955 rows. Compact on purpose, no indentation and no spaces after
    # separators, because no person reads it.
    with open(os.path.join(OUT, "rows.json"), "w", encoding="utf-8") as fh:
        json.dump({"cols": ["name", "acr", "href", "sector", "where", "where_sub", "org",
                            "be_cr", "checks_passed", "unjudged",
                            "x", "s", "o", "st", "a", "cat", "l"],
                   "rows": getattr(page_index, "rowdata", [])},
                  fh, separators=(",", ":"), ensure_ascii=False)

    w("states.html", shell(
        "The states", "/states", page_states(load("data/legibility.json", {})),
        desc=("Every Indian state whose budget this register can read, one page each, with "
              "what each one funds that no national portal lists, and the states whose "
              "budgets cannot be read at all."),
        canon=SITE_BASE + "/states"))
    w("divergence.html", shell(
        "Divergence", "/divergence",
        page_divergence(census, dbt, load("data/registry.json", {}),
                        load("data/classification.json", {}), entries=entries,
                        leg=load("data/legibility.json", {})),
        desc=(f"Karnataka runs {myscheme_state_counts(entries, census).get('Karnataka', 0):,} "
              f"welfare schemes, or {(dbt or {}).get('states', {}).get('Karnataka') or 0:,}, "
              "depending which government portal you ask. Three official sources, counted "
              "side by side."),
        canon=SITE_BASE + "/divergence"))
    w("audit.html", shell(
        "Audit", "/audit",
        page_audit(load("data/cag/reports.json", {}), load("data/cag/audited.json", {})),
        desc=("Every audit report the Comptroller and Auditor General of India has tabled, "
              "and which government schemes have been audited at all."),
        canon=SITE_BASE + "/audit"))
    # A register page for every state listed without a classifier. Fifteen files rather
    # than 16,689, and the right shape for the claim: these rows belong to a state's book
    # and are shown inside it.
    os.makedirs(os.path.join(OUT, "state"), exist_ok=True)
    leg_by_state = {r["state"]: r for r in (load("data/legibility.json", {}) or {}).get("states", [])}
    # EVERY state gets one, not only the unclassified ones. A classifier decides which
    # lines this register will call schemes; it does not make the rest of the state's book
    # stop existing. Haryana's Plan Memo names 970 lines and 184 clear the listing bar, and
    # the other 786 are still what Haryana published.
    for key, st_name in sorted(STATE_OF.items()):
        sd = load(f"data/{key}/schemes.json", {}) or {}
        if not sd.get("entries"):
            continue
        w(os.path.join("state", f"{key}.html"), shell(
            f"{st_name}'s budget", f"/state/{key}",
            page_state(key, st_name, sd, leg_by_state.get(st_name) or {},
                       load(f"data/{key}/classification.json", {}) or {}),
            desc=(f"{len(sd['entries']):,} lines from {st_name}'s own budget, at the level "
                  f"the state files schemes at, with its codes, heads of account and "
                  f"provisions."),
            canon=f"{SITE_BASE}/state/{key}"))

    # Cloudflare Pages answers an unknown path with 404.html when one exists, and with the
    # INDEX PAGE and HTTP 200 when one does not. That is how 15,108 dead links stayed
    # invisible: every one of them served a reader the whole 10 MB register, and a crawler
    # 23,955 copies of the same page under different URLs.
    w("404.html", shell(
        "Not found", "/",
        '<div class="eyebrow">404</div>'
        '<h1 class="pagetitle">There is nothing at this address</h1>'
        '<p class="standfirst">A scheme page may have moved. When a state has no '
        'classifier, its rows are on that state&rsquo;s own register page, not on one '
        'page each. You can search the whole register from the front page.</p>'
        '<p><a class="dl" href="/">Go to the register</a> '
        '<a class="dl" href="/divergence">See the divergence page</a></p>',
        desc="No page at this address in the Schemes Register."))
    # The catalogue as data, beside the page that renders it. Same shape as rows.json:
    # positional, no indentation, because nobody reads it and 2,804 copies of six field
    # names is the kind of weight that made this page 1,074 KB in the first place.
    with open(os.path.join(OUT, "audit.json"), "w", encoding="utf-8") as fh:
        json.dump({"cols": ["title", "government", "kind", "sector", "tabled", "url"],
                   "rows": getattr(page_audit, "rowdata", [])},
                  fh, separators=(",", ":"), ensure_ascii=False)

    w("changes.html", shell(
        "Changes", "/changes", page_changes(load("data/changes.json", {}), load("data/watchlist.json", {})),
        desc="What Indian government scheme records changed between monthly snapshots.",
        canon=SITE_BASE + "/changes"))

    n = 0
    for en in entries:
        # Rows that already point somewhere (a state register page) get no page here.
        if en.get("href"):
            continue
        c = en["checks"]
        title = seo_title(en["name"], (c or {}).get("short"), en)
        body = (page_scheme(c, status, enrich, en) if c
                else page_unlisted(en, status))
        # The description is the scheme's own words where it has any, because that is
        # what a reader searching the scheme's name is looking for. Where there is no
        # myScheme record, say which sources do name it: that is the finding.
        if c and c.get("brief"):
            d = " ".join(c["brief"].split())
        elif c:
            d = (f"{en['name']}: {c['passed']} of {c['total']} documentation checks "
                 f"passed on myScheme.")
        else:
            d = (f"{en['name']} is named by "
                 f"{', '.join(SOURCE_LABEL[k] for k in en['sources'])}"
                 + (" and resembles a page on myScheme." if similar_pages(en)
                    else " and is not listed on myScheme."))
        canon = f"{SITE_BASE}/scheme/{en['slug']}"
        # A myScheme record is dated by the snapshot it last changed in; anything else
        # changes only when a new snapshot is parsed, so it carries that snapshot's date.
        lastmod[f"scheme/{en['slug']}"] = last_changed.get((c or {}).get("slug"), snap)
        # Breadcrumbs through the state's own budget page where the scheme came from one,
        # so a search result shows whose book named it rather than a bare URL.
        crumbs = [("The Schemes Register", SITE_BASE + "/")]
        if len(en["sources"]) == 1 and en["sources"][0] in STATE_OF:
            k = en["sources"][0]
            crumbs.append((f"{STATE_OF[k]}'s budget", f"{SITE_BASE}/state/{k}"))
        crumbs.append((en["name"], canon))
        service = {"@context": "https://schema.org", "@type": "GovernmentService",
                   "name": en["name"], "description": d, "url": canon}
        if (c or {}).get("short") and c["short"] != en["name"]:
            service["alternateName"] = c["short"]
        place = place_of(en)
        if place:
            service["areaServed"] = {"@type": "Place",
                                     "name": "India" if place == "Government of India" else place}
        if en.get("org"):
            service["provider"] = {"@type": "GovernmentOrganization", "name": en["org"]}
        if en.get("category"):
            service["serviceType"] = en["category"]
        w(os.path.join("scheme", f"{en['slug']}.html"),
          shell(title, "/", body, depth=1, desc=d, canon=canon, ld=[
              {"@context": "https://schema.org", "@type": "BreadcrumbList",
               "itemListElement": [{"@type": "ListItem", "position": i + 1, "name": nm, "item": u}
                                   for i, (nm, u) in enumerate(crumbs)]},
              service]))
        n += 1

    # A sitemap because most pages are reachable only through a JS-filtered table, and a
    # crawler that does not run the filter will never see them.
    #
    # Built from the pages actually WRITTEN, not from the entries. It used to list one URL
    # per entry, and once rows that live on a state register page stopped getting a page of
    # their own that was 15,108 URLs pointing at nothing. A sitemap of 404s is worse than no
    # sitemap: it is a list this register hands a crawler saying these exist.
    urls = [f.replace(".html", "") if f != "index.html" else ""
            for _, f in ROUTES] + ["releases"]  # written below, and not a nav route
    urls += sorted(f"state/{n[:-5]}" for n in os.listdir(os.path.join(OUT, "state"))
                   if n.endswith(".html"))
    urls += sorted(f"scheme/{n[:-5]}" for n in os.listdir(os.path.join(OUT, "scheme"))
                   if n.endswith(".html"))
    with open(os.path.join(OUT, "sitemap.xml"), "w", encoding="utf-8") as fh:
        fh.write('<?xml version="1.0" encoding="UTF-8"?>\n'
                 '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n')
        for u in urls:
            fh.write(f"<url><loc>{SITE_BASE}/{u}</loc>"
                     f"<lastmod>{lastmod.get(u, snap)}</lastmod></url>\n")
        fh.write("</urlset>\n")
    # Every release cut so far, served as it was cut (tools/release.py), and a page saying
    # how to cite one.
    _release().publish(ROOT, OUT)
    w("releases.html", shell(
        "Releases", "/releases", page_releases(load(os.path.join(OUT, "releases", "index.json"), {})),
        desc="Monthly releases of the Schemes Register: each a CSV under a code that never changes, "
             "with its SHA-256, to cite.",
        canon=SITE_BASE + "/releases"))

    with open(os.path.join(OUT, "robots.txt"), "w", encoding="utf-8") as fh:
        fh.write("User-agent: *\nAllow: /\n"
                 f"Sitemap: {SITE_BASE}/sitemap.xml\n")

    return n


def audit_text(out_dir):
    """Reject em-dashes in anything a reader sees. En-dashes are fine.

    Checked at build time rather than trusted to discipline: page copy is written in a
    dozen f-strings across this file, and a house rule that is not enforced is a rule
    that comes back. Script and style bodies are excluded because they are not prose.
    """
    bad = []
    for root, _, files in os.walk(out_dir):
        for fn in files:
            if not fn.endswith((".html", ".md")):
                continue
            path = os.path.join(root, fn)
            with open(path, encoding="utf-8") as fh:
                t = fh.read()
            t = re.sub(r"<script.*?</script>", "", t, flags=re.S)
            t = re.sub(r"<style.*?</style>", "", t, flags=re.S)
            t = html.unescape(t)
            if "\u2014" in t:
                n = t.count("\u2014")
                snippet = t[max(0, t.index("\u2014") - 45): t.index("\u2014") + 45]
                bad.append((os.path.relpath(path, out_dir), n,
                            " ".join(snippet.split())))
    return bad


def selftest():
    bad = 0

    def check(label, got, want):
        nonlocal bad
        ok = got == want
        bad += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f"\n        want {want!r}\n        got  {got!r}"))

    rec = {"slug": "a", "name": "A", "short": "", "checks": [], "passed": 0, "total": 0}
    page = page_scheme(dict(rec, documents_md="1. Aadhaar Card.\n1. Land papers."), {})
    check("a scheme page lists the documents required",
          "<h2>Documents required</h2>" in page and "<li>Land papers.</li>" in page, True)
    check("a long list is not cut short",
          "<li>last</li>" in page_scheme(dict(rec, documents_md="1. form\n" * 2000 + "1. last"), {}), True)
    check("a scheme with no list has no such section",
          "Documents required" in page_scheme(dict(rec, documents_md=""), {}), False)
    en = {"slug": "a", "name": "A", "detail": {}, "checks": dict(rec, documents_md="1. PAN")}
    check("the JSON carries the documents", export_record(en)["documents_required"], "1. PAN")
    check("...and null where no list was read",
          export_record({"slug": "b", "name": "B", "detail": {}})["documents_required"], None)
    llms = " ".join(llms_txt(1, {}).split())
    check("llms.txt asks for a User-Agent and says it is not stored",
          "Please send a `User-Agent` that names your app (for example `my-app/1.0`). We don't store "
          "it, and we don't track who you are." in llms, True)
    check("llms.txt claims no counting it does not do",
          "counts of how each mode" in llms or "count calls by app" in llms, False)
    ut = {"state": ["Andaman and Nicobar Islands"], "level_value": "state"}
    check("acronym gets its place and the word people search",
          seo_title("ANIDAS", None, ut), "ANIDAS: Andaman and Nicobar Islands scheme")
    check("a name that already says what it is gets only the place",
          seo_title("Disability Allowance Scheme", None, ut),
          "Disability Allowance Scheme, Andaman and Nicobar Islands")
    check("central schemes name the government",
          seo_title("Pradhan Mantri Kisan Samman Nidhi", "PM-KISAN", {"level_value": "central"}),
          "Pradhan Mantri Kisan Samman Nidhi (PM-KISAN), Government of India")
    check("a Union Budget line with no level is central",
          seo_title("Samagra Shiksha", None, {"sources": ["budget", "outcome"]}),
          "Samagra Shiksha: Government of India scheme")
    check("several states are not one place",
          seo_title("XYZ", None, {"state": ["Goa", "Kerala"], "level_value": "state"}),
          "XYZ: government scheme")
    check("a long name drops the acronym rather than the place",
          seo_title("A" * 66, "AA", ut), "A" * 66 + ": Andaman and Nicobar Islands scheme")
    check("a name that already says the place is not told it twice",
          seo_title("The Andaman & Nicobar Islands Disability Allowance Scheme", "ANIDAS", ut),
          "The Andaman & Nicobar Islands Disability Allowance Scheme (ANIDAS)")
    check("a name already carrying a bracket gets no generated acronym",
          seo_title("Marriage Assistance (JKBOCWWB)", "MAJKBOCWWB", {"state": ["Goa"]}),
          "Marriage Assistance (JKBOCWWB): Goa scheme")
    check("yojana in Devanagari is already a scheme",
          seo_title("कृषक योजना", None, {"state": ["Uttar Pradesh"]}),
          "कृषक योजना, Uttar Pradesh")
    near = {"slug": "sduk", "name": "Skill Development", "merge_reason": "x"}
    check("a Union line resembling a state's page names that page once",
          [p for _, p in similar_pages({"detail": {"budget": {"state_page": near},
                                                   "outcome": {"state_page": near}, "dbt": {}}})], [near])
    check("a line whose record a closer line holds names that record",
          [p for _, p in similar_pages({"detail": {"budget": {"listed_as": near}}})], [near])
    check("a line resembling no page names none", similar_pages({"detail": {"budget": {}}}), [])
    cite = "Comptroller and Auditor General of India, Report No. 4 of 2010, X, Union Government, p. 3."
    f = {"field": "start", "value": "1995", "as_named": "Mid-Day Meal", "government": "Central",
         "host": "Ministry of Education", "citation": cite}
    block = cag_block({"name": "PM POSHAN", "detail": {"cag": {"facts": [
        dict(f, relation="same", compared="differs", other="myScheme: open date 2018-03-08"),
        dict(f, relation="predecessor_of", as_named="NGRBA", basis="not stated in the report")]}}})
    check("CAG facts carry the printed citation", cite in block, True)
    check("a differing fact notes what the register's source says", "open date 2018-03-08" in block, True)
    check("a predecessor's facts are headed by its own name", "NGRBA" in block and "replaced by this" in block, True)
    check("a link from outside the report says so", "not stated in the report" in block, True)
    check("an entry with no CAG facts gets no block", cag_block({"name": "x", "detail": {}}), "")
    SLUG.update({"Nutrient Based Subsidy": "nutrient-based-subsidy"})
    draft = cag_block({"name": "Concession Scheme", "detail": {"cag": {
        "government": "Central", "facts": [f], "replaced_by": ["Nutrient Based Subsidy"], "note": "n"}}})
    check("a draft links to the scheme that replaced it",
          '<a href="/scheme/nutrient-based-subsidy">Nutrient Based Subsidy</a>' in draft, True)
    rows = [{"slug": "x", "row_key": "2011 02 101 AA", "detail": {}},
            {"slug": "x", "row_key": "2011 02 101 AB", "detail": {}},
            {"slug": "y", "detail": {"budget": {"demand_no": 9, "statement": "stat4b"}}},
            {"slug": "y", "detail": {"budget": {"demand_no": 21, "statement": "stat4b"}}},
            {"slug": "z", "detail": {}}]
    disambiguate(rows)
    check("colliding pages are told apart by what identifies them, not by position",
          [r["slug"] for r in rows],
          ["x-2011-02-101-aa", "x-2011-02-101-ab", "y-demand-9-4b", "y-demand-21-4b", "z"])
    long = [{"slug": "a" * 80, "row_key": k, "detail": {}} for k in ("K1", "K2")]
    disambiguate(long)
    check("a long name keeps the suffix that tells it apart",
          [r["slug"][-3:] for r in long] + [len(long[0]["slug"]) <= 80], ["-k1", "-k2", True])
    check("a line the classifier calls a budget head is not titled a scheme",
          seo_title("Actual Recoveries (CS)", None, {"sources": ["budget"], "classified": "budget head",
                                                     "detail": {"budget": {"demand_no": 12}}}),
          "Actual Recoveries (CS): Union Budget line, Demand No. 12")
    tag = ld_script({"name": "a </script><b> — b"})
    check("structured data cannot close its own script tag", "</script><b>" in tag[:-9], False)
    check("structured data stays valid JSON",
          json.loads(tag.split(">", 1)[1].rsplit("<", 1)[0])["name"], "a </script><b> — b")
    return bad


def main():
    ap = argparse.ArgumentParser(description="Build the static site into site/_out.")
    ap.add_argument("--self-test", action="store_true")
    if ap.parse_args().self_test:
        print("build self-test")
        raise SystemExit(1 if selftest() else 0)
    n = build()
    print(f"built site/_out: {len(ROUTES)} pages + {n:,} scheme pages")
    bad = audit_text(OUT)
    if bad:
        print(f"\nem-dashes in reader-facing text ({len(bad)} file(s)):")
        for f, k, snip in bad[:8]:
            print(f"  {f}  x{k}   ...{snip}...")
        raise SystemExit(1)
    if n == 0:
        print("  (no scheme pages: run parse/explode.py then parse/checks.py first)")


if __name__ == "__main__":
    main()
