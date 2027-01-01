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
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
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

LEIPZIG_CENTER = (51.3397, 12.3731)
SKILLS_MAX_KM = 30.0  # 25 km query radius plus a small buffer

def loc_distance_km(lat, lon):
    from math import radians, sin, cos, sqrt, atan2
    R = 6371.0
    dlat = radians(lat - LEIPZIG_CENTER[0])
    dlon = radians(lon - LEIPZIG_CENTER[1])
    a = sin(dlat / 2) ** 2 + cos(radians(LEIPZIG_CENTER[0])) \
        * cos(radians(lat)) * sin(dlon / 2) ** 2
    return 2 * R * atan2(sqrt(a), sqrt(1 - a))

def pick_target_location(locs, max_km):
    """Nearest listed location within max_km of Leipzig, or None."""
    best = None
    for l in locs:
        adr = (l or {}).get("adresse") or {}
        ort = adr.get("ort") or ""
        lat, lon = l.get("breite"), l.get("laenge")
        if lat is None or lon is None:
            if any(p in ort.lower() for p in TARGET_PLACES):
                return (ort, 0.0)
            continue
        d = loc_distance_km(lat, lon)
        if best is None or d < best[1]:
            best = (ort, d)
    if best and best[1] <= max_km:
        return best
    return None

# A title that names a sales territory/region must cover the Leipzig area,
# otherwise the posting is field work for somewhere else.
TERRITORY_RE = re.compile(
    r"vertriebs(?:gebiet|region)\s+([a-z\u00e4\u00f6\u00fc\u00df \-]{3,30})|"
    r"region\s+([a-z\u00e4\u00f6\u00fc\u00df \-]{3,30})", re.I)
TERRITORY_OK = ["ost", "sachsen", "mitteldeutschland", "deutschland", "dach",
                "leipzig", "halle", "berlin-brandenburg"]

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


def http_get_bytes(url, timeout=30):
    req = urllib.request.Request(url, headers=dict(UA))
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read()


# --- requirement section -------------------------------------------------
# A wide-lane ad is judged on what it actually demands, not on keywords found
# anywhere in the page. karriere.leipzig.de was the first fixture: its ad states
# the degree under "Das bringen Sie mit", and the listing blurb never does.
REQ_HEAD = re.compile(
    r"(das bringen sie mit|was sie mitbringen|ihr profil|ihre qualifikation\w*|"
    r"qualifikationsprofil|anforderungsprofil|das erwarten wir|voraussetzungen|"
    r"anforderungen)\s*:?", re.I)
REQ_STOP = re.compile(
    r"(wir bieten|das erwartet sie|das bieten wir|ihre aufgaben|ihre arbeitsbereiche|"
    r"aufgabengebiet|wir freuen uns|benefits|kontakt|ihre bewerbung|bewerbung|"
    r"verg[uü]tung|arbeitszeit|eintritt|standort)", re.I)


def requirement_text(html):
    """The ad's own requirement block: structured field first, then the heading."""
    m = re.search(r'"qualifications"\s*:\s*"((?:[^"\\]|\\.){20,4000})"', html)
    if m:
        try:
            return strip_tags(json.loads('"' + m.group(1) + '"'))
        except Exception:
            pass
    txt = strip_tags(re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S))
    h = REQ_HEAD.search(txt)
    if not h:
        return ""
    seg = txt[h.end():h.end() + 2500]
    st = REQ_STOP.search(seg)
    if st and st.start() > 60:
        seg = seg[:st.start()]
    return seg.strip()


NEG_BEFORE = re.compile(r"(nicht|keine[nrs]?|ohne|kein)\s+(?:\w+\s+){0,4}$", re.I)
NEG_AFTER = re.compile(r"^\s*(?:\w+\s+){0,3}?(?:nicht|keine[nrs]?)\s+"
                       r"(?:n(?:o|ö|oe)tig|erforderlich|zwingend|vorausgesetzt|verlangt|"
                       r"vorgeschrieben|Bedingung)", re.I)


def _negated(m, text):
    """'eine abgeschlossene Ausbildung ist nicht noetig' is not a demand."""
    if NEG_BEFORE.search(text[max(0, m.start() - 60):m.start()]):
        return True
    return bool(NEG_AFTER.search(text[m.end():m.end() + 60]))


def qual_level(text, has_text):
    """(level, note) for a block of requirement text."""
    deg = None
    for m in DEGREE_RE.finditer(text):
        if not _negated(m, text):
            deg = m
            break
    opn = OPEN_RE.search(text)
    if deg and opn:
        return "check", "Abschluss genannt, aber auch Quereinstieg moeglich: " + snippet(opn, text)
    if opn:
        return "open", "Laut Anzeige ohne formalen Abschluss moeglich: " + snippet(opn, text)
    if deg:
        return "degree", "Laut Anzeige verlangt: " + snippet(deg, text)
    if has_text:
        return "unknown", "In der Anzeige steht keine klare Anforderung. Beim Arbeitgeber nachfragen."
    return "unknown", "Anforderung steht nur in der Anzeige (hier nur der Titel gelesen). Bitte dort pruefen."


# --- ad documents --------------------------------------------------------
# Where a listing links its own ad document (docx/pdf), the document is the
# source of truth for the deadline: KuHstall's doc says 31.12.2026 while the
# listing page says 31.01.2027.
DOC_LINK = re.compile(r'href="([^"]+\.(?:docx?|pdf))"', re.I)
DOC_DEADLINE = re.compile(
    r"(?:bewerbungsfrist|bewerbungsschluss|bewerbungen?\s+bis|bewerbung\s+bis|"
    r"bis\s+(?:zum\s+)?|sp[aä]testens|einsendeschluss)[^0-9]{0,200}"
    r"(\d{1,2}\.\s*\d{1,2}\.\s*\d{2,4}|\d{1,2}\.\s*[A-Za-z\u00e4\u00d6\u00fc\u00df]+\s+\d{4})", re.I)


def glue_spaced_digits(text):
    """docx files with letter-spacing split numbers: '31.12.202 6' -> '31.12.2026'."""
    return re.sub(r"(\d{1,2}\.\s*\d{1,2}\.\s*\d{2,3})\s+(\d)\b", r"\1\2", text)


def doc_text(url):
    """Text of a linked ad document. docx via zipfile, pdf via pdftotext."""
    low = url.lower().split("?")[0]
    try:
        data = http_get_bytes(url, timeout=25)
    except Exception:
        return ""
    if low.endswith((".docx", ".doc")):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                return glue_spaced_digits(
                    strip_tags(z.read("word/document.xml").decode("utf-8", "replace")))
        except Exception:
            return ""
    if low.endswith(".pdf"):
        try:
            out = subprocess.run(["pdftotext", "-", "-"], input=data,
                                 capture_output=True, timeout=40)
            return re.sub(r"\s+", " ", out.stdout.decode("utf-8", "replace")).strip()
        except Exception:
            return ""
    return ""


def ad_doc_deadline(html, base_url):
    """Deadline stated in the linked ad document, else None."""
    for href in DOC_LINK.findall(html or ""):
        u = urllib.parse.urljoin(base_url, href)
        txt = doc_text(u)
        if not txt:
            continue
        m = DOC_DEADLINE.search(txt)
        if m:
            d = parse_de_date(m.group(1))
            if d:
                return d
    return None


def later_deadline(a, b):
    """The later of two ISO deadlines, ignoring junk.

    A deadline can be extended after an ad was first scraped (KuHstall moved from
    31.12.2026 to 31.01.2027 while its linked document kept the old date), and a
    card that looks closed is worse than one that looks open: it makes her skip a
    live opportunity. So a refresh may only move a deadline forward.
    """
    ok = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    vals = [d for d in (a, b) if isinstance(d, str) and ok.match(d)]
    return max(vals) if vals else None


def refresh_row(o, prev_row):
    """Merge a known row with today's scrape: the deadline may only move forward.

    Every other field comes from today's scrape, so this is the one place an
    existing row is allowed to change.
    """
    prev = prev_row or {}
    o["deadline"] = later_deadline(o.get("deadline"), prev.get("deadline"))
    return o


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
# Fit and qualification classifier: show creative and cultural work first,
# drop clearly unsuitable roles, and show the qualification requirement per
# opening.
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
    r"stellvertretende|geschäftsführ|geschaeftsfuehr|direktion|direktor|koordinator|referent|"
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

# --- wide lane (Eyal, 2026-12-28): culture and education titles that the strict
# default-deny filter drops. They are published separately, capped, and never
# mixed into the main list, so a looser net cannot swamp the deck.
WIDE_TITLE = re.compile(
    r"kultur|museum|theater|kunst|musik|vermittl|bildung|soziokultur|jugend|kinder|"
    r"ferien|workshop|atelier|festival|chor|orchester|bibliothek|p[aä]dagog|"
    r"volkshochschule|kursleit|dozent|honorar|freiberuf", re.I)
# Hard rules that hold in both lanes: no gastronomy, no sales, no nursing or
# care work, no social work, no school or Kita leadership, no internships.
WIDE_HARD = re.compile(
    r"koch|k[uü]che|kellner|servicekraft|restaurant|gastronom|caf[eé]|b[aä]cker|metzger|"
    r"vertrieb|\bsales\b|verkauf|akquise|kundenbetreu|kundenberater|callcenter|"
    r"fundraising|sponsoring|"
    r"pflege|betreuungskraft|alltagsbegleit|sozialarbeit|sozialp[aä]dagog|heilp[aä]dagog|"
    r"heilerzieh|bew[aä]hrungshilfe|"
    r"schulleit|rektor|direktion|direktor|kita-leit|kitaleit|einrichtungsleit|bereichsleit|"
    r"teamleit|gruppenleit|gesch[aä]ftsf[uü]hr|"
    r"leitung|\bhead\b|vorstand|f[uü]hrungskraft|"
    r"praktik|ausbildung|azubi|\bfsj\b|bundesfreiwillig|werkstudent|"
    r"reinigung|fahrer|hausmeister|sicherheit|bewachung", re.I)
WIDE_CAP = int(os.environ.get("WIDE_CAP", "15"))
CHILD_CTX = re.compile(r"kinder|jugend|freizeit|ferien|wohngruppe|kita\b|heim\b|unterkunft|unterkünfte|lebenshilfe|diakonie", re.I)
PROJECT_ASSIST = re.compile(r"projektassistenz|projektmitarbeit", re.I)
NONPROFIT = re.compile(
    r"\bverein|e\.\s?v\.|diakon|caritas|ggmbh|gemeinn[uü]tzig|stiftung|\bawo\b|\bdrk\b|"
    r"lebenshilfe|soziokultur|jugendhilfe|jugendarbeit|kinder|inklusion|kulturverein", re.I)



# ---------------------------------------------------------------------------
# Skills-first classifier (second search): roles matching the app's skills
# profile (languages, people-facing and creative work) instead of the strict
# wanted-role families. Feasibility still matters: the same qualification
# levels apply.
# ---------------------------------------------------------------------------
EXCLUDE_SKILLS = re.compile(
    r"pflege|k[u\u00fc]chen|koch\b|fahrer|reinigung|hausmeister|[a\u00e4]rztin|\barzt\b|sanit[a\u00e4]r|"
    r"fenster|trockenbau|innenausbau|g[a\u00e4]rtner|sicherheit|aufsicht|logop|ergotherap|"
    r"physiotherap|zahn|fachangestellte|notfallsanit|rettungs|"
    r"praktikum|praktikant|ausbildung\b|auszubildend|freiwilligendienst|bundesfreiwillig|fsj|"
    r"lehrer|lehrkraft|erzieher|heilp[a\u00e4]dagog|schulleit|rektor|ingenieur|elektrik|mechanik|"
    r"schreiner|tischler|maurer|lager|kommissionier|produktions|maschinen|stapler|"
    r"gesch[a\u00e4]ftsf\u00fchr|geschaeftsfuehr|\bdirektor\b|controlling|"
    r"steuerberat|rechtsanwalt|jurist|notar|bilanzbuch|senior\b|director|architect|vertriebsleiter|leitung\b|werkstudent|keine\s+kundenbetreuung", re.I)
ROLE_SKILLS = re.compile(
    r"kundenbetreu|kundenservice|kundenberat|kundenmanager|customer\s*(service|support|care|success)|"
    r"client\s*(service|support)|vertrieb|sales|account\s*manager|business\s*development|"
    r"innendienst|verkauf|hotline|call\s*center|telefonist|"
    r"sprachmittl|dolmetsch|\u00fcbersetz|uebersetz|"
    r"interkulturell|community|migrations?(?:berat|begleit|assist)|integrations?(?:berat|begleit|assist)|"
    r"office\s*manager|b\u00fcroassist|sekret[a\u00e4]r|projektassist|empfang", re.I)
LANG_RE = re.compile(r"ukrainisch|russisch|ukraine|osteurop|russland", re.I)

# Clear mismatches for this app's target candidate: regulated finance roles
# and technical/specialist product sales that need domain training.
# Language-flagged roles (fit 3) survive -- the employer explicitly asks for
# the profile's strongest skill there.
DOMAIN_RE = re.compile(
    r"\bbank\b|banken|finanz|baufinanz|versicherung|privatkundenberater|firmenkundenberater|"
    r"\bsap\b|azure|m365|microsoft|it-security|robotik|automatisierung|molek\u00fcl|spektroskopie|"
    r"k\u00e4lte|klima\b|geb\u00e4udetechnik|geb\u00e4udeausstattung|tore\b|t\u00fcren|schranken|verladetechnik|"
    r"fahrzeugwaagen|yard|dentaltechnik|sauerstofftherapie|pharma|schmierstoffe|bauelemente|"
    r"schiffbau|\bkfz\b|automotive|fahrzeugbewertung|technical\s*sales|presales|aviation|"
    r"technische[r/s]?\s+(vertriebsmitarbeiter|innendienst|kundenberater|assistent)|druckvorstufe", re.I)

FAMILY_LABELS = [
    (re.compile(r"sprachmittl|dolmetsch|\u00fcbersetz|uebersetz", re.I), "Sprachmittlung / Dolmetschen"),
    (re.compile(r"vertrieb|sales|account\s*manager|business\s*development|innendienst|verkauf", re.I), "Vertrieb / Business Development"),
    (re.compile(r"kundenbetreu|kundenservice|kundenberat|kundenmanager|customer\s*(service|support|care|success)|client\s*(service|support)|hotline|call\s*center|telefonist", re.I), "Kundenbetreuung / Support"),
    (re.compile(r"interkulturell|community|migrations?(?:berat|begleit|assist)|integrations?(?:berat|begleit|assist)", re.I), "Community / interkulturelle Arbeit"),
    (re.compile(r"office\s*manager|b\u00fcroassist|sekret[a\u00e4]r|projektassist|empfang", re.I), "Buero / Organisation"),
]

def family_label(title, text):
    for rx, label in FAMILY_LABELS:
        if rx.search(title):
            return label
    for rx, label in FAMILY_LABELS:
        if rx.search(text):
            return label
    return "Sprachen / Kundenkontakt"

# Language-based clear mismatch: the app's candidate works in German,
# Ukrainian and Russian. Ads that REQUIRE good English or another foreign
# language are clear mismatches. "Englisch von Vorteil" (an advantage, not a
# requirement) does not match.
LANG_MISMATCH_RE = re.compile(
    r"(gute[rn]?|sehr\s+gute[rn]?|flie\u00dfende[rn]?|verhandlungssichere[rn]?)\s+"
    r"(deutsch-\s*und\s+)?englischkenntnisse|"
    r"englisch(?:kenntnisse)?\s*(?:in\s+wort\s+und\s+schrift\s+)?"
    r"(erforderlich|vorausgesetzt|zwingend|pflicht)|"
    r"(fluent|business[-\s]fluent|proficient)\s+english|english\s+(is\s+)?required|"
    r"(gute[rn]?\s+)?franz\u00f6sischkenntnisse|"
    r"spanischkenntnisse\s+(erforderlich|vorausgesetzt)", re.I)

# A title that names another working language is a clear mismatch too.
TITLE_LANG_RE = re.compile(
    r"franz\u00f6sisch|spanisch|italienisch|niederl\u00e4ndisch|portugiesisch|"
    r"chinesisch|japanisch|t\u00fcrkisch|polnisch|tschechisch", re.I)

LANG_SOFT = re.compile(
    r"m\u00f6glichst|w\u00fcnschenswert|von\s+vorteil|von\s+nutzen|idealerweise", re.I)

def lang_mismatch(hay):
    """First unsoftened language-requirement match, or None."""
    for m in LANG_MISMATCH_RE.finditer(hay):
        pre = hay[max(0, m.start() - 12):m.start()]
        if LANG_SOFT.search(pre):
            continue
        return m
    return None

def classify_skills(title, text, source_has_text):
    """Return (excluded, fit 0-3, qualLevel, qualNote, rank, familyLabel, tier)."""
    if EXCLUDE_SKILLS.search(title):
        return True, 0, "", "", 0, "", ""
    hay = title + " " + text
    if TITLE_LANG_RE.search(title) or lang_mismatch(hay):
        return True, 0, "", "", 0, "", ""
    # Default-deny: the TITLE must positively name a skills-based role family.
    if not ROLE_SKILLS.search(title):
        return True, 0, "", "", 0, "", ""
    lang = LANG_RE.search(hay)
    fit = 3 if lang else 2
    if fit < 3 and DOMAIN_RE.search(title):
        return True, 0, "", "", 0, "", ""
    label = family_label(title, hay)
    if lang and "Sprachen" not in label:
        label = label + " (Ukrainisch/Russisch von Vorteil)"
    level, note = qual_level(hay, source_has_text)
    if level == "degree" and fit < 3:
        return True, fit, level, note, 0, "", ""
    rank = fit * 10 + {"open": 5, "check": 2, "unknown": 1, "degree": 0}[level]
    return False, fit, level, note, rank, label, "core"


def snippet(m, text, width=70):
    if not m:
        return ""
    a, b = max(0, m.start() - width), min(len(text), m.end() + width)
    return "…" + re.sub(r"\s+", " ", text[a:b]).strip() + "…"


def classify(title, text, source_has_text):
    """Return (excluded, fit 0-3, qualLevel, qualNote, rank, tier).

    tier is "core" for the strict default-deny lane and "wide" for a culture or
    education title that only the looser lane accepts.
    """
    hay = title + " " + text
    if EXCLUDE_TITLE.search(title) or not CONTEXT_OK.search(hay):
        return wide_or_drop(title, hay)
    # Default-deny: the TITLE must positively name one of the wanted role families.
    if not ROLE_TITLE.search(title):
        ok = (PROJECT_ASSIST.search(title) and NONPROFIT.search(hay)) or \
             (BETREU.search(title) and CHILD_CTX.search(hay))
        if not ok:
            return wide_or_drop(title, hay)
    if CREATIVE.search(hay):
        fit = 3 if CREATIVE.search(title) else 2
    elif True:
        fit = 2
    else:
        fit = 0
    if fit == 0:
        return wide_or_drop(title, hay)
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
        return wide_or_drop(title, hay, fit, level, note)
    rank = fit * 10 + {"open": 5, "check": 2, "unknown": 1, "degree": 0}[level]
    return False, fit, level, note, rank, "core"


def wide_or_drop(title, hay, fit=0, level="", note=""):
    """The looser lane: a culture or education title the strict filter rejects.

    It still has to name culture or education, still has to sit in the target
    area, and still has to survive the hard rules that hold everywhere.
    """
    if WIDE_HARD.search(title) or not WIDE_TITLE.search(title):
        return True, 0, "", "", 0, ""
    if not level:
        level, note = qual_level(hay, True)
        fit = 2
    if level == "degree" and fit < 3:
        return True, fit, level, note, 0, ""
    rank = fit * 10 + {"open": 5, "check": 2, "unknown": 1, "degree": 0}[level]
    return False, fit, level, note, rank, "wide"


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
def fetch_ba_jobs(term, wo, umkreis, angebotsart, published_since_days,
                  max_pages=MAX_PAGES):
    for page in range(1, max_pages + 1):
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


def ba_to_opportunity(job, search="rollen"):
    refnr = job.get("referenznummer")
    title = job.get("stellenangebotsTitel")
    if not refnr or not title:
        return None
    if search == "rollen" and not is_relevant(title, job.get("hauptberuf") or ""):
        return None
    vz = job.get("veroeffentlichungszeitraum") or {}
    bis = vz.get("bis")
    if bis and bis < date.today().isoformat():
        return None
    locs = job.get("stellenlokationen") or []
    ort = ""
    if locs:
        ort = ((locs[0] or {}).get("adresse") or {}).get("ort") or ""
    if search == "skills":
        picked = pick_target_location(locs, SKILLS_MAX_KM)
        if picked is None:
            return None
        ort = picked[0] or ort
        m = TERRITORY_RE.search(title)
        if m:
            terr = (m.group(1) or m.group(2) or "").strip().lower().strip(".,-")
            ok = (not terr) or any(k in terr for k in TERRITORY_OK) \
                or any(p in terr for p in TARGET_PLACES)
            if not ok:
                return None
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


def collect_bundesagentur(registry, add, errors, terms=None, search="rollen"):
    if terms is None:
        terms = registry["terms"]
    locations = registry["locations"]
    home = registry.get("homeArea") or {}
    wo = os.environ.get("FEED_HOME") or home.get("wo")
    km = os.environ.get("FEED_RADIUS_KM") or home.get("umkreis")
    if wo and km:
        locations = [{"wo": wo, "umkreis": int(km)}]
    arten = registry.get("angebotsarten", [1])
    if search == "skills":
        arten = [1]  # jobs only, no apprenticeships in the skills pass
    since = registry.get("veroeffentlichtseitTage", 100)
    n = 0
    for loc in locations:
        for term in terms:
            for art in arten:
                try:
                    for job in fetch_ba_jobs(term, loc["wo"], loc["umkreis"],
                                             art, since,
                                             max_pages=3 if search == "skills" else MAX_PAGES):
                        o = ba_to_opportunity(job, search)
                        # Skills pass: classify_skills drops titles without a
                        # skills role family anyway, so skip the detail fetch.
                        if o and search == "skills" and (not ROLE_SKILLS.search(o["title"])
                                                       or EXCLUDE_SKILLS.search(o["title"])):
                            continue
                        if o and o["id"] not in registry.setdefault("_seen", set()):
                            registry["_seen"].add(o["id"])
                            o["_text"] = fetch_ba_text(o["id"][3:])
                        if o and add(o, job.get("firma") or "", search):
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
                # The id must survive the next run: Python's hash() of a string is
                # randomized per process, so a hash-derived id changed on every run
                # and every SLICE job came back as "new" the next morning.
                mid = re.search(r'id="awsm-list-item-(\d+)"', block)
                uid = "s" + mid.group(1) if mid else hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]
                o = opp("slice", "SLICE Kulturjobboerse", uid,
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

# Link text that is navigation, not a job title: the Lebenshilfe page carries a
# "weiterlesen" link next to every card, and it used to arrive as a job.
JUNK_TITLE = re.compile(r"^(weiterlesen|mehr( lesen)?|lesen|details|zur stelle|"
                        r"bewerben|jetzt bewerben|hier klicken|mehr erfahren)[.!]?$", re.I)


def collect_lebenshilfe(add, errors):
    n = 0
    try:
        html = http_get(LH_URL)
        for path, jid, raw_title in LH_RE.findall(html):
            title = strip_tags(raw_title)
            if not title or len(title) > 140 or JUNK_TITLE.match(title) or len(title) < 8:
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
# halle.de/karriere/stellenangebote redirects (303) to this third-party board;
# job links must be built on the board's host, not on halle.de (404s).
HALLE_BASE = "https://stadt-halle.stellen.center"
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
                    HALLE_BASE + path, "Stadt Halle (Saale).", "Halle (Saale)")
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
            # the entry's own ad document (docx/pdf), if it links one
            hp = html.find(title[:40])
            doc = ""
            if hp > 0:
                dm2 = DOC_LINK.search(html[hp:hp + 4000])
                if dm2:
                    doc = urllib.parse.urljoin(SOZIO_URL, dm2.group(1))
            o = opp("sozio", "Soziokultur Sachsen", slugify(provider + "-" + title, 60),
                    title + " (" + provider + ")", SOZIO_URL,
                    provider + ", " + place + ".", place,
                    parse_de_date(dm.group(1)) if dm else None)
            o["_text"] = blk
            if doc:
                o["_doc"] = doc
            if add(o, provider):
                n += 1
    except Exception as e:
        errors.append("soziokultur-sachsen: %s" % e)
    return n


# Opportunity-id prefix each source writes, so a disabled source's stored jobs
# can be carried over untouched instead of being retired en masse.
ID_PREFIX = {
    "bundesagentur-jobsuche": "ba",
    "stadt-leipzig-karriere": "stadt",
    "bkj-jobs": "bkj",
    "slice-jobboerse": "slice",
    "awo-leipzig": "awo",
    "lebenshilfe-leipzig": "lh",
    "diakonie-leipzig": "diakonie",
    "stadt-halle": "halle",
    "fiz-leipzig": "fiz",
    "geyserhaus": "geyser",
    "kulturmanagement": "km",
    "soziokultur-sachsen": "sozio",
}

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


MY_PREFIXES = set(ID_PREFIX.values())


def id_owner_prefix(oid):
    return oid.split("-", 1)[0]


def is_foreign(oid):
    """An id this pipeline does not produce. Its own agent owns its life cycle."""
    return id_owner_prefix(oid) not in MY_PREFIXES


GONE_MARKERS = re.compile(
    r"(nicht mehr verf[uü]gbar|stelle (?:ist )?(?:bereits )?besetzt|"
    r"anzeige (?:ist )?(?:nicht mehr|abgelaufen)|abgelaufen|"
    r"bewerbungsfrist (?:ist )?(?:abgelaufen|beendet)|no longer available|"
    r"this (?:job|position) is (?:no longer|closed)|stelle wurde besetzt)", re.I)


def original_state(url):
    """Is the original ad still there? True live, False gone, None unverifiable.

    Retirement needs a verified answer: a miss on a listing page or a bare status
    code proves nothing about the original, and a false retirement removes a job
    that was still open.
    """
    if not url:
        return None
    try:
        html = http_get(url, timeout=20)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return False
        return None
    except Exception:
        return None
    text = strip_tags(html)[:4000]
    if len(text) < 200:
        return None
    if GONE_MARKERS.search(text):
        return False
    return True


# ---------------------------------------------------------------------------
def main():
    here = sys.path[0]
    with open(here + "/sources.json", encoding="utf-8") as f:
        registry = json.load(f)

    # Preflight: replay every scraper against the portals' current listings so a
    # redesign shows up as a warning instead of a source that quietly adds nothing.
    try:
        guard = here + "/feed_guard.py"
        if os.path.exists(guard) and os.environ.get("FEED_GUARD", "1") != "0":
            r = subprocess.run([sys.executable, guard], capture_output=True,
                               text=True, timeout=900)
            print((r.stdout or "").strip()[-3000:])
            if r.returncode != 0:
                print("::warning::feed guard: a source looks broken, changed or "
                      "unreachable (see the guard lines above); the feed still runs")
    except Exception as e:
        print("feed guard skipped: %s" % e)

    seen = {}
    seen_sig = set()
    seen_urls = set()
    wide_found = []
    wide_ids = set()
    prev_by_url = {}          # filled after the collectors run, read by add()
    errors = []
    dropped = []
    per_source = {}
    ran_at = datetime.now().isoformat(timespec="seconds")

    def add(o, employer, search="rollen"):
        """Dedupe and register one opportunity. Returns True when added."""
        # A known job keeps its old id even if the scraper now derives ids
        # differently: otherwise it would retire and come back as "new".
        prev_id = prev_by_url.get((o.get("url") or "").lower().rstrip("/"))
        if prev_id and prev_id != o["id"]:
            o["id"] = prev_id
        if o["id"] in seen:
            return False
        text = o.pop("_text", "") or ""
        if search == "skills":
            excluded, fit, level, note, rank, fam, tier = classify_skills(
                o["title"], o.get("description", "") + " " + text, bool(text))
            o["fitLabel"] = fam
        else:
            excluded, fit, level, note, rank, tier = classify(
                o["title"], o.get("description", "") + " " + text, bool(text))
        if excluded:
            dropped.append(o["id"])
            return False
        if tier == "wide":
            if o["id"] in wide_ids or len(wide_found) >= WIDE_CAP:
                dropped.append(o["id"])
                return False
            if not in_target_area(o.get("location", ""), o.get("description", "")):
                dropped.append(o["id"])
                return False
            # The wide lane matches titles, so read the ad itself before
            # publishing: a posting that demands a degree or a specialist
            # qualification she does not have is noise, not a lead.
            try:
                ad_html = http_get(o["url"], timeout=20)
            except Exception:
                ad_html = ""
            if ad_html:
                req = requirement_text(ad_html)
                if req:
                    # The ad's own requirement block decides; fall back to the
                    # whole page only when the page names no such section.
                    lvl2, note2 = qual_level(req, True)
                else:
                    lvl2, note2 = qual_level(strip_tags(ad_html)[:6000], True)
                if lvl2 == "degree":
                    dropped.append(o["id"])
                    return False
                level, note = lvl2, note2
                rank = fit * 10 + {"open": 5, "check": 2, "unknown": 1, "degree": 0}[level]
                # A linked ad document beats the listing for the deadline.
                doc = o.pop("_doc", "") or ""
                try:
                    d2 = ad_doc_deadline(doc, o["url"]) if doc else ad_doc_deadline(ad_html, o["url"])
                except Exception:
                    d2 = None
                # The ad document used to win outright, which kept a stale date
                # when the listing was extended afterwards; the later date wins.
                o["deadline"] = later_deadline(o.get("deadline"), d2)
            wide_ids.add(o["id"])
            o["search"] = search
            o["fit"] = fit
            o["qualLevel"] = level
            o["qualNote"] = note
            o["rank"] = rank
            o["tier"] = "wide"
            wide_found.append(o)
            return True
        o["search"] = search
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
        terms_b = registry.get("termsSkills") or []
        if terms_b:
            per_source["bundesagentur-jobsuche-skills"] = collect_bundesagentur(
                registry, add, errors, terms=terms_b, search="skills")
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
    prev_opps = {}
    prev_wide = {}
    prev_doc = {}
    try:
        with open(here + "/data.json", encoding="utf-8") as f:
            prev = json.load(f)
            prev_doc = prev if isinstance(prev, dict) else {}
            old_retire = set(prev.get("retire", []))
            for o in prev.get("opportunities", []):
                old[o["id"]] = o.get("firstSeen")
                prev_opps[o["id"]] = o
                if o.get("url"):
                    prev_by_url[(o["url"] or "").lower().rstrip("/")] = o["id"]
            for w in prev.get("wide", []):
                prev_wide[w["id"]] = w
    except Exception:
        pass

    # A source that is switched off but keeps its stored jobs (keepExisting):
    # carry those entries over unchanged rather than retiring the whole block.
    carried = 0
    for s in registry["sources"]:
        if s.get("enabled") or not s.get("keepExisting"):
            continue
        prefix = ID_PREFIX.get(s["sourceId"])
        if not prefix:
            continue
        for oid, o in prev_opps.items():
            if oid.startswith(prefix + "-") and oid not in seen:
                seen[oid] = o
                carried += 1
    # Entries another agent writes into this file (its own id prefix) are carried
    # verbatim: this pipeline cannot see their sources, so it must not retire them.
    foreign = 0
    for oid, o in prev_opps.items():
        if oid not in seen and is_foreign(oid):
            seen[oid] = o
            foreign += 1
    if carried:
        print(json.dumps({"carriedFromDisabledSources": carried}))
    if foreign:
        print(json.dumps({"carriedForeignEntries": foreign}))

    # Retirement: only a verified-gone original retires an entry. A job that was
    # merely missing from today's listing stays, and an unverifiable one stays.
    retire_added, kept_unverified = [], []
    markers = dict(prev_doc.get("verifiedRetirements") or {})
    today_iso = datetime.now(ZoneInfo("Europe/Berlin")).date().isoformat()
    for oid, o in prev_opps.items():
        if oid in seen or is_foreign(oid):
            continue
        state = original_state(o.get("url") or "")
        if state is False:
            retire_added.append(oid)
            # The deck only shows a card as inactive when a marker says who
            # checked and when; without it the job just disappears.
            markers.setdefault(oid, {"reason": "original_unavailable",
                                     "checkedOn": today_iso})
        else:
            seen[oid] = o
            kept_unverified.append(oid)
    if kept_unverified:
        print(json.dumps({"keptBecauseOriginalUnverifiable": len(kept_unverified),
                          "ids": kept_unverified[:10]}))
    now_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    new_ids = []
    for oid, o in seen.items():
        if oid in old:
            o["firstSeen"] = old[oid] or now_iso
            # Only the deadline is ever refreshed on a known row, and only forward.
            refresh_row(o, prev_opps.get(oid))
        else:
            o["firstSeen"] = now_iso
            new_ids.append(oid)
    first_run = not old
    # The wide lane: this run's looser finds first, then recent ones still valid,
    # never more than WIDE_CAP in total and never older than 45 days.
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    wide_out = []
    taken = set()
    for o in wide_found:
        o["firstSeen"] = prev_wide.get(o["id"], {}).get("firstSeen") or now_iso
        wide_out.append(o); taken.add(o["id"])
    # No carry-forward: a wide entry is cheap to find again from the same
    # listing, and carrying one would publish it without today's ad read.
    data = {
        # Version must be strictly increasing as a string: the app shows the
        # update banner only when incoming.version > stored dataVersion.
        "version": datetime.now(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%dT%H:%M"),
        "note": "Automatisch aktualisiert (Quellen: siehe Quellenangabe je Eintrag). "
                "Nur neue IDs werden uebernommen, nichts wird ueberschrieben; "
                "eine Bewerbungsfrist wird nur nach hinten korrigiert, wenn die Quelle sie verlaengert.",
        "organisations": [],
        "opportunities": sorted(seen.values(), key=lambda o: o["id"]),
        "wide": sorted(wide_out, key=lambda o: o["id"]),
        "sourceLabels": SOURCE_LABELS,
        # Foreign ids already in the retire list stay (their agent's markers point
        # at them); this pipeline never adds one.
        "retire": sorted({i for i in (old_retire | set(retire_added)) if i not in seen}),
        "haul": {
            "ranAt": now_iso,
            "total": len(seen),
            "newCount": len(new_ids) if not first_run else len(seen),
            "newIds": sorted(new_ids) if not first_run else sorted(seen),
            "removedCount": len([i for i in old if i not in seen]),
            "droppedByFilter": len(dropped),
            "wideCount": len(wide_out),
            "perSource": per_source,
        },
    }
    if markers:
        data["verifiedRetirements"] = markers
    # Any top-level key another writer owns (verifiedRetirements and the like)
    # survives this run untouched.
    for k, v in prev_doc.items():
        if k not in data:
            data[k] = v
    with open(here + "/data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    with open(here + "/sources.json", "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in registry.items() if k != "_seen"}, f, ensure_ascii=False, indent=2)

    report = {"ranAt": ran_at, "opportunities": len(seen), "wide": len(wide_out),
              "perSource": per_source, "errors": errors}
    with open(here + "/feed-report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps({"opportunities": len(seen), "perSource": per_source,
                      "errors": errors}, ensure_ascii=False))


if __name__ == "__main__":
    main()
