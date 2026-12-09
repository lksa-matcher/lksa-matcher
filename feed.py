#!/usr/bin/env python3
"""Stage 2 feed for the Leipzig KSA Matcher app.

Reads sources.json (source registry). For every ENABLED source it retrieves
vacancies and writes data.json in the app's non-destructive merge format
(only new ids are adopted by the app; existing entries and notes are never
overwritten). Standard library only.

Automated sources and how each is retrieved:
- bundesagentur-jobsuche: unofficial-but-public JSON endpoint that the
  official Jobsuche website itself uses (X-API-Key: jobboerse-jobsuche).
  All BA calls are isolated in fetch_ba_jobs() so the source can be swapped.
- stadt-leipzig-karriere, bkj-jobs, slice-jobboerse, awo-leipzig,
  lebenshilfe-leipzig: polite HTML reads of public, robots-permitted listing
  pages (one request per page, delays between requests). No logins, no
  circumvention, no apply-forms. Parsers are per-source functions below.

Manual sources stay in sources.json as manual-link records and are not
retrieved; their registry entries say why.
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime
from zoneinfo import ZoneInfo

# A job survives only if its title or main profession matches one of these
# substrings (broad searches return unrelated hits).
RELEVANCE = [
    "schul", "assistenz", "begleitung", "inklusion", "pädagog", "paedagog",
    "kunst", "kreativ", "kultur", "museum", "theater", "werkstatt",
    "kurs", "workshop", "honorar", "therap", "ganztag", "erzieher",
    "sozial", "kita", "integration", "bildung", "jugend", "freizeit", "hort",
    "mentor", "ferien", "dozent",
]

# Places the non-BA sources may cover: only close to Leipzig (about one hour or less by public transport, conservative).
TARGET_PLACES = [
    "leipzig", "markkleeberg", "schkeuditz", "taucha", "rackwitz", "rötha",
    "rotha", "delitzsch", "borsdorf", "zwenkau", "gro\u00dfp\u00f6sna",
    "grosspoesna", "p\u00f6sna", "markranstädt", "böhlen", "boehlen",
    "naunhof", "brandis", "krostitz", "wiedemar", "bennewitz",
]

GERMAN_MONTHS = {
    "januar": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4, "mai": 5,
    "juni": 6, "juli": 7, "august": 8, "september": 9, "oktober": 10,
    "november": 11, "dezember": 12,
}

UA = {"User-Agent": "lksa-matcher-feed/1.0 (personal job search; daily run)",
      "Accept": "text/html,application/json"}
DELAY_S = 0.7

BA_BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
BA_KEY = "jobboerse-jobsuche"  # public client id used by the official site
BA_DETAIL = "https://www.arbeitsagentur.de/jobsuche/jobdetail/"
PAGE_SIZE = 50
MAX_PAGES = 4


def http_get(url, headers=None, timeout=30, encoding="utf-8"):
    h = dict(UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read().decode(encoding, errors="replace")


def strip_tags(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s)).strip()


def slugify(title, maxlen=48):
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return (s[:maxlen] or "eintrag").strip("-")


def parse_de_date(text):
    """'04.01.27' or '15. Januar 2027' -> ISO date string or None."""
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", text)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = 2000 + y if y < 100 else y
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None
    m = re.search(r"(\d{1,2})\.\s*([A-Za-zäÄ]+)\s+(\d{4})", text)
    if m:
        mo = GERMAN_MONTHS.get(m.group(2).lower())
        if mo:
            try:
                return date(int(m.group(3)), mo, int(m.group(1))).isoformat()
            except ValueError:
                return None
    return None


def in_target_area(*texts):
    hay = " ".join(t for t in texts if t).lower()
    return any(p in hay for p in TARGET_PLACES)


def is_relevant(*texts):
    hay = " ".join(t for t in texts if t).lower()
    return any(k in hay for k in RELEVANCE)


# ---------------------------------------------------------------------------
# Fit and qualification classifier (feedback from the user: show creative and
# cultural work first, drop clearly unsuitable roles, show the qualification
# requirement per opening). Profile: transferable skills in art and creative
# education with children, no confirmed state-recognised qualification, no
# teaching/theatre/dance roles, no adult education.
# ---------------------------------------------------------------------------
EXCLUDE_TITLE = re.compile(
    r"schulleit|schuldirekt|rektor|schulleiter|sozialarbeiter|sozialp[aä]dagog|"
    r"sozialarbeit|erzieher|lehrer|lehrkraft|referendar|psycholog|therapeut|"
    r"pflege|k[uü]chen|koch\b|beigeordnet|fachbereichsleit|amtsleit|abteilungsleit|"
    r"sachbearbeit|ingenieur|g[aä]rtner|fahrer|reinigung|hausmeister|heilp[aä]dagog|"
    r"heilerzieh|kinderpfleg|sozialassistent|ergotherap|logop|[aä]rztin|\barzt\b|"
    r"bibliothek|verwaltung|jurist|betreuungskraft|alltagsbegleit|erzieherin|"
    r"erwachsenenbildung|theaterp[aä]dagog|tanzp[aä]dagog|tanzlehrer|theaterlehrer|"
    r"kita-leit|kitaleit|einrichtungsleit|bereichsleit|teamleit|gruppenleit|"
    r"stellvertretende|geschäftsführ|geschaeftsfuehr|direktor|koordinator|referent|"
    r"sicherheit|aufsicht|intensivp|gefl[uü]chtet|asyl|pers[oö]nliche assistenz|b[aä]der|marketing|software|\bmaler|konzepter|digital|beratung|schulbegleit|schulassistenz|schulhelfer|schulbetreu|integrationshelf|integrationsbegleit|"
    r"inklusionsassist|inklusionshelf|inklusionsbegleit|einzelfallhilf|kitabegleit|lernbegleit|lernhilfe|"
    r"ganztag|nachhilfe|schulsozial|erwachsene|senior|altenbetreu|demenz|facharzt|[aä]rztin|[aä]rzt\b|\bleiter(?:in)?\b|\bleitung\b|programmverantwortlich|kaufm[aä]nnisch|sanit[aä]r|fenster|trockenbau|innenausbau|governance|technische|veranstaltungstechnik|praktikum|praktikant|ausbildung\b|auszubildend|freiwilligendienst|bundesfreiwillig|fsj",
    re.I)
CREATIVE = re.compile(
    r"kunst(?!stoff)|kreativ|k[uü]nstler|museum|theater|kultur|workshop|werkstatt|atelier|"
    r"musik|tanz|gestalt|malen|mal(kurs|schule)|t[oö]pfer|handwerk|ausstellung|"
    r"kursleit|dozent|honorar|freiberuf|vermittl|film|foto|design", re.I)
SUPPORT = re.compile(
    r"assistenz|begleitung|begleiter|ganztag|hort|betreuung|inklusion|"
    r"integrationsbegleit|schulbegleit|p[aä]dagogische mitarbeit|unterst[uü]tz", re.I)
DEGREE_RE = re.compile(
    r"studium|hochschulabschluss|fachhochschul|bachelor|master\b|diplom|"
    r"universit[aä]tsabschluss|staatlich anerkannt|heilpraktiker|abgeschlossene[nrs]?\s+(?:\w+\s+){0,3}"
    r"(?:berufs)?(?:ausbildung|studium)|berufsabschluss|fachschul|abgeschlossene "
    r"(?:qualifikation|ausbildung)|qualifizierte[rn]? abschluss|anerkannte[rn]? abschluss", re.I)
OPEN_RE = re.compile(
    r"ohne\s+(?:formale[nr]?\s+|abgeschlossene[nr]?\s+|besondere[nr]?\s+)?"
    r"(?:berufs)?(?:ausbildung|qualifikation|abschluss|vorkenntnis)|quereinstei|"
    r"keine\s+(?:formale|besondere|spezielle)[nr]?\s+(?:vorkenntnis|qualifikation|ausbildung)|"
    r"auch ohne|studierende|nebenberuflich|auf honorarbasis|honorarkraft|"
    r"erfahrung\s+(?:in|mit)\s+[^.]{0,40}\s+gen[uü]gt|keine vorkenntnisse", re.I)


ROLE_TITLE = re.compile(
    r"mentor|\bpate\b|patenschaft|freizeit|jugendtreff|jugendclub|ferienprogramm|"
    r"ferienbetreu|ferienangebot|ferienspiel|kunst(?!stoff)|kreativ|k[uü]nstler|museumsp|kulturvermittl|"
    r"kursleit|workshop|atelier|malkurs|malschule", re.I)
BETREU = re.compile(r"betreuung|betreuer", re.I)
CONTEXT_OK = re.compile(
    r"kinder|jugend|ferien|wohngruppe|\bkita\b|museum|kunstschule|kunstp[aä]d|kreativp[aä]d|kulturvermittl|"
    r"\bverein|e\.\s?v\.|diakon|caritas|ggmbh|gemeinn[uü]tzig|stiftung|lebenshilfe|soziokultur|unterkunft|unterk[uü]nfte", re.I)
CHILD_CTX = re.compile(r"kinder|jugend|freizeit|ferien|wohngruppe|kita\b|heim\b|unterkunft|unterkünfte|lebenshilfe|diakonie", re.I)
PROJECT_ASSIST = re.compile(r"projektassistenz|projektmitarbeit", re.I)
NONPROFIT = re.compile(
    r"\bverein|e\.\s?v\.|diakon|caritas|ggmbh|gemeinn[uü]tzig|stiftung|\bawo\b|\bdrk\b|"
    r"lebenshilfe|soziokultur|jugendhilfe|jugendarbeit|kinder|inklusion|kulturverein", re.I)


def snippet(m, text, width=70):
    if not m:
        return ""
    a, b = max(0, m.start() - width), min(len(text), m.end() + width)
    return "…" + re.sub(r"\s+", " ", text[a:b]).strip() + "…"


def classify(title, text, source_has_text):
    """Return (excluded, fit 0-3, qualLevel, qualNote, rank)."""
    if EXCLUDE_TITLE.search(title):
        return True, 0, "", "", 0
    hay = title + " " + text
    # Default-deny: the TITLE must positively name one of the wanted role families.
    if not CONTEXT_OK.search(hay):
        return True, 0, "", "", 0
    if not ROLE_TITLE.search(title):
        ok = (PROJECT_ASSIST.search(title) and NONPROFIT.search(hay)) or \
             (BETREU.search(title) and CHILD_CTX.search(hay))
        if not ok:
            return True, 0, "", "", 0
    if CREATIVE.search(hay):
        fit = 3 if CREATIVE.search(title) else 2
    elif True:
        fit = 2
    else:
        fit = 0
    if fit == 0:
        return True, 0, "", "", 0
    deg, opn = DEGREE_RE.search(hay), OPEN_RE.search(hay)
    if deg and opn:
        level, note = "check", "Abschluss genannt, aber auch Quereinstieg moeglich: " + snippet(opn, hay)
    elif opn:
        level, note = "open", "Laut Anzeige ohne formalen Abschluss moeglich: " + snippet(opn, hay)
    elif deg:
        level, note = "degree", "Laut Anzeige verlangt: " + snippet(deg, hay)
    elif source_has_text:
        level, note = "unknown", "In der Anzeige steht keine klare Anforderung. Beim Arbeitgeber nachfragen."
    else:
        level, note = "unknown", "Anforderung steht nur in der Anzeige (hier nur der Titel gelesen). Bitte dort pruefen."
    if level == "degree" and fit < 3:
        return True, fit, level, note, 0
    rank = fit * 10 + {"open": 5, "check": 2, "unknown": 1, "degree": 0}[level]
    return False, fit, level, note, rank


def opp(source_id, source_name, uid, title, url, description, location,
        deadline=None):
    return {
        "id": source_id + "-" + uid,
        "organisationId": None,
        "title": title.strip(),
        "url": url,
        "description": description + " Quelle: " + source_name
                       + " (automatisch uebernommen, bitte pruefen).",
        "track": "unclear",
        "hoursMin": None,
        "hoursMax": None,
        "location": location or "",
        "deadline": deadline,
    }


# ---------------------------------------------------------------------------
# Bundesagentur fuer Arbeit (API)
# ---------------------------------------------------------------------------
def fetch_ba_jobs(term, wo, umkreis, angebotsart, published_since_days):
    for page in range(1, MAX_PAGES + 1):
        params = {
            "was": term, "wo": wo, "umkreis": umkreis,
            "angebotsart": angebotsart,
            "veroeffentlichtseit": published_since_days,
            "size": PAGE_SIZE, "page": page,
        }
        url = BA_BASE + "/pc/v6/jobs?" + urllib.parse.urlencode(params)
        payload = json.loads(http_get(url, headers={
            "X-API-Key": BA_KEY, "Accept": "application/json"}))
        items = payload.get("ergebnisliste") or []
        for item in items:
            yield item
        if len(items) < PAGE_SIZE:
            break
        time.sleep(DELAY_S)


BA_DETAIL_API = BA_BASE + "/pc/v4/jobdetails/"


def fetch_ba_text(refnr):
    import base64
    try:
        u = BA_DETAIL_API + base64.b64encode(refnr.encode()).decode()
        j = json.loads(http_get(u, headers={"X-API-Key": BA_KEY, "Accept": "application/json"}))
        time.sleep(0.3)
        parts = [j.get("stellenangebotsBeschreibung") or "", j.get("hauptberuf") or "",
                 j.get("alternativBeruf1") or "", j.get("alternativBeruf2") or ""]
        return " ".join(strip_tags(x) for x in parts if x)
    except Exception:
        return ""


def ba_to_opportunity(job):
    refnr = job.get("referenznummer")
    title = job.get("stellenangebotsTitel")
    if not refnr or not title:
        return None
    if not is_relevant(title, job.get("hauptberuf") or ""):
        return None
    vz = job.get("veroeffentlichungszeitraum") or {}
    bis = vz.get("bis")
    if bis and bis < date.today().isoformat():
        return None
    locs = job.get("stellenlokationen") or []
    ort = ""
    if locs:
        ort = ((locs[0] or {}).get("adresse") or {}).get("ort") or ""
    firma = job.get("firma") or ""
    published = job.get("datumErsteVeroeffentlichung") or vz.get("von") or ""
    hauptberuf = job.get("hauptberuf") or ""
    parts = []
    if firma:
        parts.append(firma + ".")
    if hauptberuf and hauptberuf.lower() not in title.lower():
        parts.append("Beruf: " + hauptberuf + ".")
    if published:
        parts.append("Veroeffentlicht: " + published + ".")
    return opp("ba", "Bundesagentur fuer Arbeit", refnr, title,
               BA_DETAIL + urllib.parse.quote(refnr, safe=""),
               " ".join(parts), ort, bis or None)


def collect_bundesagentur(registry, add, errors):
    terms = registry["terms"]
    locations = registry["locations"]
    home = registry.get("homeArea") or {}
    wo = os.environ.get("FEED_HOME") or home.get("wo")
    km = os.environ.get("FEED_RADIUS_KM") or home.get("umkreis")
    if wo and km:
        locations = [{"wo": wo, "umkreis": int(km)}]
    arten = registry.get("angebotsarten", [1])
    since = registry.get("veroeffentlichtseitTage", 100)
    n = 0
    for loc in locations:
        for term in terms:
            for art in arten:
                try:
                    for job in fetch_ba_jobs(term, loc["wo"], loc["umkreis"],
                                             art, since):
                        o = ba_to_opportunity(job)
                        if o and o["id"] not in registry.setdefault("_seen", set()):
                            registry["_seen"].add(o["id"])
                            o["_text"] = fetch_ba_text(o["id"][3:])
                        if o and add(o, job.get("firma") or ""):
                            n += 1
                except Exception as e:
                    errors.append("bundesagentur (%s/%s/art%s): %s"
                                  % (term, loc["wo"], art, e))
                time.sleep(DELAY_S)
    return n


# ---------------------------------------------------------------------------
# Stadt Leipzig (karriere.leipzig.de) - server-rendered list, robots: Allow
# ---------------------------------------------------------------------------
LEIPZIG_LIST = "https://karriere.leipzig.de/stellenangebote/?start=%d"
LEIPZIG_RE = re.compile(
    r'href="(https://karriere\.leipzig\.de/stellenangebote/([A-Za-z0-9/.-]+?)-de-j(\d+)\.html)"[^>]*>(.*?)</a>',
    re.S)


def collect_stadt_leipzig(add, errors):
    n = 0
    seen_ids = set()
    try:
        for start in range(0, 120, 12):
            html = http_get(LEIPZIG_LIST % start)
            found = 0
            for url, slug, jid, raw_title in LEIPZIG_RE.findall(html):
                if jid in seen_ids:
                    continue
                seen_ids.add(jid)
                found += 1
                title = strip_tags(raw_title)
                if title.lower().startswith("intern:"):
                    continue  # internal postings, open to city employees only
                if not is_relevant(title):
                    continue
                o = opp("stadt", "Stadt Leipzig Karriere", "j" + jid, title,
                        url, "Stadt Leipzig.", "Leipzig")
                if add(o, "Stadt Leipzig"):
                    n += 1
            if found == 0:
                break
            time.sleep(DELAY_S)
    except Exception as e:
        errors.append("stadt-leipzig: %s" % e)
    return n


# ---------------------------------------------------------------------------
# BKJ Jobs (bkj.de/jobs) - kulturpaedagogische Stellen, list page
# ---------------------------------------------------------------------------
BKJ_URL = "https://www.bkj.de/jobs/?posts_per_page=48"
BKJ_BLOCK = re.compile(r'<a class="link type--job" href="([^"]+)">(.*?)</a>', re.S)


def collect_bkj(add, errors):
    n = 0
    try:
        html = http_get(BKJ_URL)
        for url, block in BKJ_BLOCK.findall(html):
            mt = re.search(r'<h3 class="h3--teaser">(.*?)</h3>', block, re.S)
            ml = re.search(r'<span class="location"[^>]*>.*?location_on</span>\s*(.*?)\s*</span>', block, re.S)
            md = re.search(r'<span class="deadline"[^>]*>.*?calendar_clock</span>\s*bis\s*(.*?)\s*</span>', block, re.S)
            if not mt:
                continue
            title = strip_tags(mt.group(1))
            loc = strip_tags(ml.group(1)) if ml else ""
            if not in_target_area(loc, title):
                continue
            deadline = parse_de_date(md.group(1)) if md else None
            jid = re.search(r"/job/([^/]+)/?$", url)
            o = opp("bkj", "BKJ Jobs", jid.group(1) if jid else slugify(title),
                    title, url, "Kulturpaedagogische Stelle (BKJ).", loc,
                    deadline)
            if add(o, ""):
                n += 1
    except Exception as e:
        errors.append("bkj: %s" % e)
    return n


# ---------------------------------------------------------------------------
# SLICE Kunst- und Kulturjobboerse (yourslice.de) - AWSM Jobs listing
# ---------------------------------------------------------------------------
SLICE_URL = "https://www.yourslice.de/jobs-finden/?paged=%d"
SLICE_ITEM = re.compile(r'<div class="awsm-job-listing-item[^"]*"[^>]*>(.*?)(?=<div class="awsm-job-listing-item|<!--/row-->|$)', re.S)


def collect_slice(add, errors):
    n = 0
    try:
        for page in range(1, 4):
            html = http_get(SLICE_URL % page)
            items = SLICE_ITEM.findall(html)
            if not items:
                break
            for block in items:
                mt = re.search(r'<h2 class="awsm-job-post-title">\s*<a href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
                if not mt:
                    continue
                url, title = mt.group(1), strip_tags(mt.group(2))
                ml = re.search(r'awsm-job-specification-job-location[^>]*>.*?awsm-job-specification-term">([^<]+)<', block, re.S)
                loc = strip_tags(ml.group(1)) if ml else ""
                if not in_target_area(loc, title, url):
                    continue
                md = re.search(r'Bewerbungsfrist:</span>\s*<span[^>]*>([^<]+)<', block)
                deadline = parse_de_date(md.group(1)) if md else None
                o = opp("slice", "SLICE Kulturjobboerse",
                        slugify(title) + "-" + str(abs(hash(url)) % 100000),
                        title, url, "Kulturjob (SLICE).", loc, deadline)
                if add(o, ""):
                    n += 1
            time.sleep(DELAY_S)
    except Exception as e:
        errors.append("slice: %s" % e)
    return n


# ---------------------------------------------------------------------------
# AWO Leipzig Stadtverband - accordion listing on the career page
# ---------------------------------------------------------------------------
AWO_URL = "https://www.awo-leipzig-stadt.de/karriere/aktuelle-stellenausschreibungen/"
AWO_ITEM = re.compile(r'<h5 class="et_pb_toggle_title">(.*?)</h5>\s*<div class="et_pb_toggle_content[^"]*">(.*?)(?=<h5 class="et_pb_toggle_title|$)', re.S)


def collect_awo(add, errors):
    n = 0
    try:
        html = http_get(AWO_URL)
        for raw_title, raw_body in AWO_ITEM.findall(html):
            title = strip_tags(raw_title)
            if not title or len(title) > 140:
                continue
            body = strip_tags(raw_body)[:400]
            if not is_relevant(title, body):
                continue
            o = opp("awo", "AWO Leipzig (Stadtverband)", slugify(title), title,
                    AWO_URL, "AWO Leipzig. " + body, "Leipzig")
            if add(o, "AWO Leipzig"):
                n += 1
    except Exception as e:
        errors.append("awo-leipzig: %s" % e)
    return n


# ---------------------------------------------------------------------------
# Lebenshilfe Leipzig - Joomla article list on /jobs
# ---------------------------------------------------------------------------
LH_URL = "https://www.lebenshilfe-leipzig.de/jobs"
LH_RE = re.compile(r'href="(/jobs\?view=article&amp;id=(\d+)[^"]*)"[^>]*>(.*?)</a>', re.S)


def collect_lebenshilfe(add, errors):
    n = 0
    try:
        html = http_get(LH_URL)
        for path, jid, raw_title in LH_RE.findall(html):
            title = strip_tags(raw_title)
            if not title or len(title) > 140:
                continue
            url = "https://www.lebenshilfe-leipzig.de" + path.replace("&amp;", "&")
            o = opp("lh", "Lebenshilfe Leipzig", jid, title, url,
                    "Lebenshilfe Leipzig.", "Leipzig")
            if add(o, "Lebenshilfe Leipzig"):
                n += 1
    except Exception as e:
        errors.append("lebenshilfe: %s" % e)
    return n


# ---------------------------------------------------------------------------
# Diakonie Leipzig - schema.org JobPosting feed (jobs.feed.json), robots: all
# allowed, site publishes llms.txt pointing to the feed on purpose
# ---------------------------------------------------------------------------
DIAKONIE_FEED = "https://akademiker.soziale-arbeit-leipzig.de/jobs.feed.json"


def collect_diakonie(add, errors):
    n = 0
    try:
        data = json.loads(http_get(DIAKONIE_FEED, headers={"Accept": "application/json"}))
        for el in data.get("dataFeedElement", []):
            it = el.get("item") or {}
            title = (it.get("title") or "").strip()
            url = it.get("url") or ""
            jid = (it.get("identifier") or {}).get("value")
            if not title or not url or not is_relevant(title):
                continue
            loc = "Leipzig"
            o = opp("diakonie", "Diakonie Leipzig", str(jid or slugify(title)),
                    title, url, "Diakonisches Werk Innere Mission Leipzig.", loc)
            if add(o, "Diakonie Leipzig"):
                n += 1
    except Exception as e:
        errors.append("diakonie-leipzig: %s" % e)
    return n


# ---------------------------------------------------------------------------
# Stadt Halle (Saale) - server-rendered job cards on halle.de/karriere
# ---------------------------------------------------------------------------
HALLE_URL = "https://halle.de/karriere/stellenangebote"
HALLE_RE = re.compile(r'<h3 class="card-title"><a [^>]*href="(/[A-Z0-9]+/[^"]+)"[^>]*>(.*?)</a>', re.S)


def collect_halle(add, errors):
    n = 0
    try:
        html = http_get(HALLE_URL)
        for path, raw in HALLE_RE.findall(html):
            title = strip_tags(raw)
            low = title.lower()
            if (not is_relevant(title) or "praktikum" in low
                    or "beigeordnet" in low or "fachbereichsleit" in low):
                continue
            o = opp("halle", "Stadt Halle (Saale)", path.split("/")[1], title,
                    "https://halle.de" + path, "Stadt Halle (Saale).", "Halle (Saale)")
            if add(o, "Stadt Halle"):
                n += 1
    except Exception as e:
        errors.append("stadt-halle: %s" % e)
    return n


# ---------------------------------------------------------------------------
# FIZ Leipzig (Kinder- und Jugendhilfe) - job cards on /jobs/
# ---------------------------------------------------------------------------
FIZ_URL = "https://fiz-leipzig.de/jobs/"
FIZ_RE = re.compile(r'<a class="job-card-link[^"]*" href="([^"]+)">\s*Zur Stelle\s*<span class="visually-hidden">:\s*(.*?)</span>', re.S)


def collect_fiz(add, errors):
    n = 0
    try:
        html = http_get(FIZ_URL)
        for url, raw in FIZ_RE.findall(html):
            title = strip_tags(raw)
            if not title or "praktikum" in title.lower():
                continue
            o = opp("fiz", "FIZ Leipzig", slugify(title), title, url,
                    "FIZ Leipzig (Kinder- und Jugendhilfe).", "Leipzig")
            if add(o, "FIZ Leipzig"):
                n += 1
    except Exception as e:
        errors.append("fiz-leipzig: %s" % e)
    return n


# ---------------------------------------------------------------------------
# GeyserHaus Leipzig (soziokulturelles Zentrum, Schulsozialarbeit)
# One static page with the current call, no list.
# ---------------------------------------------------------------------------
GEYSER_URL = "https://www.geyserhaus.de/stellenausschreibung/"


def collect_geyserhaus(add, errors):
    n = 0
    try:
        html = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", http_get(GEYSER_URL), flags=re.S)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        m = re.search(r"suchen wir\s+(?:ab[^(]{0,40}?)?(?:eine\(n\)\s+|einen\s+|eine\s+)?(.{0,160}?\((?:w/m/d|m/w/d)\))", text, re.I)
        if m:
            role = re.sub(r"^Ab \d[\d./]*\s*(eine\(n\)\s*)?", "", m.group(1).strip(), flags=re.I)
            role = re.sub(r"^[\d./\s]*(eine\(n\)\s*)?", "", role)
            title = "Schulsozialarbeit: " + role + " (GeyserHaus e.V.)"
            dm = re.search(r"Ab (\d{2}\.\d{2}\.\d{4})", text)
            o = opp("geyser", "GeyserHaus Leipzig", "stelle-" + slugify(role, 30), title,
                    GEYSER_URL, "GeyserHaus e.V., Leipziger Norden." +
                    (" Beginn ab " + dm.group(1) + "." if dm else ""), "Leipzig")
            if add(o, "GeyserHaus"):
                n += 1
    except Exception as e:
        errors.append("geyserhaus: %s" % e)
    return n


# ---------------------------------------------------------------------------
# kulturmanagement.net Stellenmarkt - regional filter (Sachsen, Sachsen-Anhalt)
# robots: only /*crawl=no is disallowed for generic agents
# ---------------------------------------------------------------------------
KM_URL = "https://www.kulturmanagement.net/Stellenmarkt,1,%d"
KM_TILE = re.compile(r'<div class="hl"><a href="(/Stellenmarkt/[^"]+,(\d+))"\s*>(.*?)</a></div>\s*<div class="text">(.*?)</div>', re.S)


def collect_kulturmanagement(add, errors):
    n = 0
    try:
        for page in range(1, 7):
            html = http_get(KM_URL % page, encoding="cp1252")
            tiles = KM_TILE.findall(html)
            if not tiles:
                break
            for path, jid, raw_title, raw_text in tiles:
                region = re.search(r"Region:\s*([^<\n]+)", raw_text)
                region = strip_tags(region.group(1)) if region else ""
                if region.lower() not in ("sachsen", "sachsen-anhalt"):
                    continue
                title = strip_tags(raw_title)
                dl = re.search(r"Bewerbungsende:\s*([0-9.]+)", raw_text)
                o = opp("km", "kulturmanagement.net", jid, title,
                        "https://www.kulturmanagement.net" + path,
                        "Kultur-Stellenmarkt, Region " + region + " (genauer Ort in der Anzeige).",
                        region, parse_de_date(dl.group(1)) if dl else None)
                if add(o, ""):
                    n += 1
            time.sleep(DELAY_S)
    except Exception as e:
        errors.append("kulturmanagement: %s" % e)
    return n


# ---------------------------------------------------------------------------
# Soziokultur Sachsen (Landesverband) - Stellenboerse of socio-cultural centres
# One page, text blocks "Stellenausschreibung <Titel> Anbieter: .. Ort: .. "
# ---------------------------------------------------------------------------
SOZIO_URL = "https://soziokultur-sachsen.de/service-foerderung/stellen-und-ausschreibungen"
SOZIO_RE = re.compile(
    r"Stellenausschreibung\s+(.+?)\s+Anbieter:\s+(.+?)\s+Ort:\s+(.+?)\s+(?:Beginn|Bewerbung bis|Arbeitszeit)", re.S)


def collect_soziokultur(add, errors):
    n = 0
    try:
        html = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", http_get(SOZIO_URL), flags=re.S)
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        for title, provider, place in SOZIO_RE.findall(text):
            title, provider, place = title.strip(), provider.strip(), place.strip()
            if len(title) > 140 or not in_target_area(place, provider):
                continue
            blk = text[text.find(title):text.find(title) + 500]
            dm = re.search(r"Bewerbung bis:\s*(\d{2}\.\d{2}\.\d{4})", blk)
            o = opp("sozio", "Soziokultur Sachsen", slugify(provider + "-" + title, 60),
                    title + " (" + provider + ")", SOZIO_URL,
                    provider + ", " + place + ".", place,
                    parse_de_date(dm.group(1)) if dm else None)
            o["_text"] = blk
            if add(o, provider):
                n += 1
    except Exception as e:
        errors.append("soziokultur-sachsen: %s" % e)
    return n


SCRAPERS = {
    "stadt-leipzig-karriere": collect_stadt_leipzig,
    "bkj-jobs": collect_bkj,
    "slice-jobboerse": collect_slice,
    "awo-leipzig": collect_awo,
    "lebenshilfe-leipzig": collect_lebenshilfe,
    "diakonie-leipzig": collect_diakonie,
    "stadt-halle": collect_halle,
    "fiz-leipzig": collect_fiz,
    "geyserhaus": collect_geyserhaus,
    "kulturmanagement": collect_kulturmanagement,
    "soziokultur-sachsen": collect_soziokultur,
}

SOURCE_LABELS = {"ba": "Bundesagentur", "stadt": "Stadt Leipzig",
                 "lh": "Lebenshilfe", "slice": "SLICE", "awo": "AWO",
                 "bkj": "BKJ", "diakonie": "Diakonie", "halle": "Stadt Halle",
                 "fiz": "FIZ Leipzig", "geyser": "GeyserHaus",
                 "km": "kulturmanagement.net", "sozio": "Soziokultur Sachsen"}


# ---------------------------------------------------------------------------
def main():
    here = sys.path[0]
    with open(here + "/sources.json", encoding="utf-8") as f:
        registry = json.load(f)

    seen = {}
    seen_sig = set()
    seen_urls = set()
    errors = []
    dropped = []
    per_source = {}
    ran_at = datetime.now().isoformat(timespec="seconds")

    def add(o, employer):
        """Dedupe and register one opportunity. Returns True when added."""
        if o["id"] in seen:
            return False
        text = o.pop("_text", "") or ""
        excluded, fit, level, note, rank = classify(
            o["title"], o.get("description", "") + " " + text, bool(text))
        if excluded:
            dropped.append(o["id"])
            return False
        o["fit"] = fit
        o["qualLevel"] = level
        o["qualNote"] = note
        o["rank"] = rank
        # cross-source: a portal card linking to a BA posting we already have
        m = re.search(r"arbeitsagentur\.de/jobsuche/jobdetail/([^/?#]+)", o["url"])
        if m and ("ba-" + m.group(1)) in seen:
            return False
        norm_url = o["url"].lower().rstrip("/")
        if norm_url in seen_urls:
            return False
        sig = (o["title"].lower().strip(), (employer or "").lower().strip(),
               o["location"].lower().strip())
        if sig in seen_sig:
            return False
        seen[o["id"]] = o
        seen_urls.add(norm_url)
        seen_sig.add(sig)
        return True

    enabled = {s["sourceId"]: s for s in registry["sources"] if s.get("enabled")}

    if "bundesagentur-jobsuche" in enabled:
        per_source["bundesagentur-jobsuche"] = collect_bundesagentur(registry, add, errors)
    for sid, fn in SCRAPERS.items():
        if sid in enabled:
            per_source[sid] = fn(add, errors)
            time.sleep(DELAY_S)

    for s in registry["sources"]:
        if s["sourceId"] in per_source:
            s["lastChecked"] = ran_at
            if not any(s["sourceId"].split("-")[0] in e or s["sourceId"] in e for e in errors):
                s["lastSuccessfulRetrieval"] = ran_at

    # firstSeen bookkeeping: keep the first-seen time of known ids, stamp new ones
    old = {}
    old_retire = set()
    try:
        with open(here + "/data.json", encoding="utf-8") as f:
            prev = json.load(f)
            old_retire = set(prev.get("retire", []))
            for o in prev.get("opportunities", []):
                old[o["id"]] = o.get("firstSeen")
    except Exception:
        pass
    now_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    new_ids = []
    for oid, o in seen.items():
        if oid in old:
            o["firstSeen"] = old[oid] or now_iso
        else:
            o["firstSeen"] = now_iso
            new_ids.append(oid)
    first_run = not old
    data = {
        # Version must be strictly increasing as a string: the app shows the
        # update banner only when incoming.version > stored dataVersion.
        "version": datetime.now(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%dT%H:%M"),
        "note": "Automatisch aktualisiert (Quellen: siehe Quellenangabe je Eintrag). "
                "Nur neue IDs werden uebernommen, nichts wird ueberschrieben.",
        "organisations": [],
        "opportunities": sorted(seen.values(), key=lambda o: o["id"]),
        "sourceLabels": SOURCE_LABELS,
        "retire": sorted((old_retire | {i for i in old if i not in seen}) - set(seen)),
        "haul": {
            "ranAt": now_iso,
            "total": len(seen),
            "newCount": len(new_ids) if not first_run else len(seen),
            "newIds": sorted(new_ids) if not first_run else sorted(seen),
            "removedCount": len([i for i in old if i not in seen]),
            "droppedByFilter": len(dropped),
            "perSource": per_source,
        },
    }
    with open(here + "/data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    with open(here + "/sources.json", "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in registry.items() if k != "_seen"}, f, ensure_ascii=False, indent=2)

    report = {"ranAt": ran_at, "opportunities": len(seen),
              "perSource": per_source, "errors": errors}
    with open(here + "/feed-report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps({"opportunities": len(seen), "perSource": per_source,
                      "errors": errors}, ensure_ascii=False))


if __name__ == "__main__":
    main()
