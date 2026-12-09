#!/usr/bin/env python3
"""Stage 2 feed for the Leipzig KSA Matcher app.

Reads sources.json (source registry). For every ENABLED source with
retrievalMethod "api-unofficial" it retrieves vacancies and writes data.json
in the app's non-destructive merge format (only new ids are adopted by the
app; existing entries and notes are never overwritten).

Standard library only, so it runs anywhere (local laptop, CI, scheduled job).

Currently automated: Bundesagentur fuer Arbeit Jobsuche (public endpoint that
the official website itself uses; unofficial, may change). All API calls are
isolated in fetch_ba_jobs() so the source can be swapped if the API changes.

Manual sources stay in sources.json as manual-link records and are not
retrieved. Their terms/robots have NOT been checked; do not enable them
without checking terms of use first.
"""
import json
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime

# A job survives only if its title or main profession matches one of these
# substrings (BA full-text search is fuzzy and returns unrelated hits).
RELEVANCE = [
    "schul", "assistenz", "begleitung", "inklusion", "pädagog", "paedagog",
    "kunst", "kreativ", "kultur", "museum", "theater", "werkstatt",
    "kurs", "workshop", "honorar", "therap", "ganztag", "erzieher",
    "sozial", "integration", "bildung", "jugend", "freizeit", "hort",
]

BASE = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
API_KEY = "jobboerse-jobsuche"  # public client id used by the official site
DETAIL_PAGE = "https://www.arbeitsagentur.de/jobsuche/jobdetail/"
PAGE_SIZE = 50
MAX_PAGES = 4
DELAY_S = 0.7


def fetch_ba_jobs(term, wo, umkreis, angebotsart, published_since_days):
    """Yield raw job dicts from the BA jobsuche endpoint for one query combo."""
    for page in range(1, MAX_PAGES + 1):
        params = {
            "was": term,
            "wo": wo,
            "umkreis": umkreis,
            "angebotsart": angebotsart,
            "veroeffentlichtseit": published_since_days,
            "size": PAGE_SIZE,
            "page": page,
        }
        url = BASE + "/pc/v6/jobs?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "X-API-Key": API_KEY,
            "Accept": "application/json",
            "User-Agent": "lksa-matcher-feed/1.0 (personal job search)",
        })
        with urllib.request.urlopen(req, timeout=30) as res:
            payload = json.loads(res.read().decode("utf-8"))
        items = payload.get("ergebnisliste") or []
        for item in items:
            yield item
        if len(items) < PAGE_SIZE:
            break
        time.sleep(DELAY_S)


def to_opportunity(job):
    refnr = job.get("referenznummer")
    title = job.get("stellenangebotsTitel")
    if not refnr or not title:
        return None
    hay = (title + " " + (job.get("hauptberuf") or "")).lower()
    if not any(k in hay for k in RELEVANCE):
        return None
    # drop expired postings
    vz = job.get("veroeffentlichungszeitraum") or {}
    bis = vz.get("bis")
    if bis and bis < date.today().isoformat():
        return None
    locs = job.get("stellenlokationen") or []
    ort = ""
    if locs:
        adr = (locs[0] or {}).get("adresse") or {}
        ort = adr.get("ort") or ""
    firma = job.get("firma") or ""
    published = job.get("datumErsteVeroeffentlichung") or vz.get("von") or ""
    hauptberuf = job.get("hauptberuf") or ""
    desc_parts = []
    if firma:
        desc_parts.append(firma + ".")
    if hauptberuf and hauptberuf.lower() not in title.lower():
        desc_parts.append("Beruf: " + hauptberuf + ".")
    if published:
        desc_parts.append("Veroeffentlicht: " + published + ".")
    desc_parts.append("Quelle: Bundesagentur fuer Arbeit (automatisch uebernommen, bitte pruefen).")
    return {
        "id": "ba-" + refnr,
        "organisationId": None,
        "title": title,
        "url": DETAIL_PAGE + urllib.parse.quote(refnr, safe=""),
        "description": " ".join(desc_parts),
        "track": "unclear",
        "hoursMin": None,
        "hoursMax": None,
        "location": ort,
        "deadline": bis or None,
    }


def main():
    here = sys.path[0]
    with open(here + "/sources.json", encoding="utf-8") as f:
        registry = json.load(f)

    terms = registry["terms"]
    locations = registry["locations"]
    arten = registry.get("angebotsarten", [1])
    since = registry.get("veroeffentlichtseitTage", 100)

    seen = {}
    seen_sig = set()
    errors = []
    report = {"ranAt": datetime.now().isoformat(timespec="seconds"), "queries": 0}

    ba = next((s for s in registry["sources"]
               if s.get("enabled") and s.get("retrievalMethod") == "api-unofficial"), None)
    if not ba:
        errors.append("no enabled api source in registry")
    else:
        for loc in locations:
            for term in terms:
                for art in arten:
                    report["queries"] += 1
                    try:
                        for job in fetch_ba_jobs(term, loc["wo"], loc["umkreis"], art, since):
                            refnr = job.get("referenznummer")
                            if not refnr or refnr in seen:
                                continue
                            opp = to_opportunity(job)
                            if not opp:
                                continue
                            sig = (opp["title"].lower().strip(),
                                   (job.get("firma") or "").lower().strip(),
                                   opp["location"].lower().strip())
                            if sig in seen_sig:
                                continue  # same posting re-listed by the agency
                            seen_sig.add(sig)
                            seen[refnr] = opp
                    except Exception as e:  # keep going; log and continue
                        errors.append("BA query failed (%s / %s / art %s): %s" % (term, loc["wo"], art, e))
                    time.sleep(DELAY_S)
        ba["lastChecked"] = report["ranAt"]
        if not errors:
            ba["lastSuccessfulRetrieval"] = report["ranAt"]

    # Version must be strictly increasing as a string: the app shows the
    # update banner only when incoming.version > the stored dataVersion.
    data = {
        "version": datetime.now().strftime("%Y-%m-%dT%H:%M"),
        "note": "Automatisch aktualisiert aus der Bundesagentur fuer Arbeit Jobsuche. "
                "Nur neue IDs werden uebernommen, nichts wird ueberschrieben.",
        "organisations": [],
        "opportunities": sorted(seen.values(), key=lambda o: o["id"]),
    }
    with open(here + "/data.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    with open(here + "/sources.json", "w", encoding="utf-8") as f:
        json.dump(registry, f, ensure_ascii=False, indent=2)

    report["opportunities"] = len(seen)
    report["errors"] = errors
    with open(here + "/feed-report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps({"opportunities": len(seen), "queries": report["queries"],
                      "errors": len(errors)}, ensure_ascii=False))
    if errors:
        for e in errors:
            print("ERROR:", e, file=sys.stderr)


if __name__ == "__main__":
    main()
