#!/usr/bin/env python3
"""Preflight guard for the matcher feed's portal scrapers.

A portal redesign does not raise an error: the regex stops matching and that
source quietly contributes nothing, so the app just shows fewer jobs. This
guard replays every scraper against the portal's current listing page and
compares what the page's markup offers against a recorded baseline, so a
redesign shows up as a warning in the run instead of silence.

  python3 feed_guard.py              # fetch live listings, compare to baseline
  python3 feed_guard.py --fixtures D # replay saved pages from directory D
  python3 feed_guard.py --drift      # self-test: break each source on purpose
  python3 feed_guard.py --record     # print a new baseline after a real change

Exit status 1 means a source looks broken; feed.py runs it before fetching and
turns that into a workflow warning rather than blocking the whole update.
Standard library only.
"""
import argparse
import importlib.util
import time
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "Chrome/131 Safari/537.36"}

# sourceId -> listing URL the scraper asks for.
SOURCES = {
    "stadt-leipzig-karriere": "https://karriere.leipzig.de/stellenangebote/?start=0",
    "bkj-jobs": "https://www.bkj.de/jobs/?posts_per_page=48",
    "slice-jobboerse": "https://www.yourslice.de/jobs-finden/?paged=1",
    "awo-leipzig": "https://www.awo-leipzig-stadt.de/karriere/aktuelle-stellenausschreibungen/",
    "lebenshilfe-leipzig": "https://www.lebenshilfe-leipzig.de/jobs",
    "diakonie-leipzig": "https://akademiker.soziale-arbeit-leipzig.de/jobs.feed.json",
    "stadt-halle": "https://halle.de/karriere/stellenangebote",
    "fiz-leipzig": "https://fiz-leipzig.de/jobs/",
    "geyserhaus": "https://www.geyserhaus.de/stellenausschreibung/",
    "kulturmanagement": "https://www.kulturmanagement.net/Stellenmarkt,1,1",
    "soziokultur-sachsen": "https://soziokultur-sachsen.de/service-foerderung/stellen-und-ausschreibungen",
}

# Recorded 2026-12-28: how many items each listing's markup offers.
BASELINE = {
    "stadt-leipzig-karriere": 20,
    "bkj-jobs": 13,
    "slice-jobboerse": 30,
    "awo-leipzig": 3,
    "lebenshilfe-leipzig": 10,
    "diakonie-leipzig": 7,
    "stadt-halle": 24,
    "fiz-leipzig": 2,
    "geyserhaus": 1,
    "kulturmanagement": 10,
    "soziokultur-sachsen": 4,
}


def plain_text(html):
    html = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def load_feed(path):
    spec = importlib.util.spec_from_file_location("matcher_feed", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.DELAY_S = 0
    return mod


def probes(feed):
    return {
        "stadt-leipzig-karriere": lambda h: len(feed.LEIPZIG_RE.findall(h)),
        "bkj-jobs": lambda h: len(feed.BKJ_BLOCK.findall(h)),
        "slice-jobboerse": lambda h: len(feed.SLICE_ITEM.findall(h)),
        "awo-leipzig": lambda h: len(feed.AWO_ITEM.findall(h)),
        "lebenshilfe-leipzig": lambda h: len(feed.LH_RE.findall(h)),
        "diakonie-leipzig": lambda h: len(json.loads(h).get("dataFeedElement", [])),
        "stadt-halle": lambda h: len(feed.HALLE_RE.findall(h)),
        "fiz-leipzig": lambda h: len(feed.FIZ_RE.findall(h)),
        # GeyserHaus is one static page: identity is the page, not a job count.
        "geyserhaus": lambda h: 1 if ("Stellenausschreibung" in h and "GeyserHaus" in h) else 0,
        "kulturmanagement": lambda h: len(feed.KM_TILE.findall(h)),
        "soziokultur-sachsen": lambda h: len(feed.SOZIO_RE.findall(plain_text(h))),
    }


def run_source(feed, sid, html):
    """Run one scraper against a page, deduping as feed.py's main() does."""
    original = feed.http_get
    feed.http_get = lambda url, headers=None, timeout=30, encoding="utf-8": html
    got, errors, seen_urls, seen_ids = [], [], set(), set()

    def add(o, employer=None):
        if o["id"] in seen_ids:
            return False
        o.pop("_text", None)
        norm = (o.get("url") or "").lower().rstrip("/")
        if norm in seen_urls:
            return False
        seen_ids.add(o["id"])
        seen_urls.add(norm)
        got.append(o)
        return True

    try:
        feed.SCRAPERS[sid](add, errors)
    finally:
        feed.http_get = original
    return got, errors


def fetch(url, tries=2):
    """Fetch a listing, retrying once: a timeout is not the same as a redesign."""
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", errors="replace"), r.geturl(), None
        except Exception as e:
            last = e
            if attempt + 1 < tries:
                time.sleep(3)
    return None, url, str(last)


def load_pages(fixtures=None):
    pages = {}
    for sid, url in SOURCES.items():
        if fixtures:
            path = os.path.join(fixtures, sid + ".html")
            with open(path, encoding="utf-8", errors="replace") as f:
                body = f.read()
            effective = url
            try:
                with open(os.path.join(fixtures, "urls.json"), encoding="utf-8") as f:
                    effective = json.load(f).get(sid, {}).get("effective", url)
            except OSError:
                pass
        else:
            body, effective, error = fetch(url)
            pages[sid] = (body, effective, error)
            continue
        pages[sid] = (body, effective, None)
    return pages


def link_problems(opps, effective):
    """A built job URL must sit on the host the listing actually lives on."""
    host = re.sub(r"^https?://", "", effective).split("/")[0].lower().lstrip("www.")
    bad = []
    for o in opps:
        u = (o.get("url") or "").lower()
        uhost = re.sub(r"^https?://", "", u).split("/")[0].lstrip("www.")
        if uhost and uhost != host:
            bad.append(f"{o.get('id')} links to {uhost}, listing is on {host}")
    return bad


def quality(opps):
    bad, ids = [], [o.get("id") for o in opps]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        bad.append(f"duplicate ids: {dupes[:3]}")
    for o in opps:
        if not (o.get("title") or "").strip():
            bad.append(f"empty title on {o.get('id')}")
        if not (o.get("url") or "").startswith("http"):
            bad.append(f"bad url on {o.get('id')}")
        if not (o.get("location") or "").strip():
            bad.append(f"empty location on {o.get('id')}")
    return bad


def _rename_markup(html):
    return html.replace('class="', 'class="v2-').replace('href="', 'data-url="')


DRIFT = {
    "stadt-leipzig-karriere": _rename_markup, "bkj-jobs": _rename_markup,
    "slice-jobboerse": _rename_markup, "awo-leipzig": _rename_markup,
    "stadt-halle": _rename_markup, "fiz-leipzig": _rename_markup,
    "kulturmanagement": _rename_markup,
    "lebenshilfe-leipzig": lambda h: h.replace('href="', 'data-url="'),
    "diakonie-leipzig": lambda h: h.replace("dataFeedElement", "items"),
    "geyserhaus": lambda h: h.replace("Stellenausschreibung", "Offene Stellen"),
    "soziokultur-sachsen": lambda h: h.replace("Stellenausschreibung", "Ausschreibung"),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--feed", default=os.path.join(HERE, "feed.py"))
    ap.add_argument("--fixtures", default=None)
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--drift", action="store_true")
    args = ap.parse_args()

    feed = load_feed(args.feed)
    probe = probes(feed)
    pages = load_pages(args.fixtures)
    results, failures = {}, []

    for sid in SOURCES:
        html, effective, fetch_error = pages[sid] if len(pages[sid]) == 3 else (*pages[sid], None)
        if html is None:
            results[sid] = {"struct": None, "kept": 0,
                            "problems": [f"could not fetch listing: {fetch_error}"]}
            continue
        if args.drift:
            html = DRIFT[sid](html)
        try:
            struct = probe[sid](html)
        except Exception as e:
            struct = -1
            print(f"::warning::{sid}: probe failed ({e})")
        opps, errors = run_source(feed, sid, html)
        problems = errors + quality(opps) + link_problems(opps, effective)
        results[sid] = {"struct": struct, "kept": len(opps), "problems": problems}

    if args.record:
        print(json.dumps({k: v["struct"] for k, v in results.items()}, indent=4))
        return 0

    for sid, r in results.items():
        before = BASELINE.get(sid, 0)
        flag = "ok"
        if r["struct"] is None:
            flag = "UNREACHABLE"     # network, not the site's markup
        elif r["problems"]:
            flag = "PROBLEM"
        elif args.drift:
            flag = "detected" if (r["struct"] or 0) < before else "MISSED"
        elif r["struct"] <= 0:
            flag = "BROKEN"
        elif before and r["struct"] < before * 0.5:
            flag = "SHRUNK"
        if flag not in ("ok", "detected"):
            failures.append(sid)
            print(f"::warning::feed guard: {sid} {flag} "
                  f"(markup {before} -> {r['struct']}, kept {r['kept']}) "
                  f"{'; '.join(r['problems'])[:160]}")
        after = "-" if r["struct"] is None else f"{r['struct']:3d}"
        print(f"  {sid:26s} markup {before:3d}->{after}  kept {r['kept']:3d}  {flag}")

    if args.drift:
        missed = [s for s in failures if (results[s]["struct"] or 0) >= BASELINE.get(s, 0)]
        print(f"drift self-test: {len(SOURCES) - len(missed)}/{len(SOURCES)} sources detected")
        return 1 if missed else 0
    print(f"feed guard: {len(failures)} problem source(s) of {len(SOURCES)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
