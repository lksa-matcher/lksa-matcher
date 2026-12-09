# Leipzig KSA Matcher

Offline-first, installable tracker for social-work and arts-education openings
in Leipzig and the region, plus a daily automated vacancy feed.

## App

Static PWA at the repository root (`index.html`, `manifest.json`, `sw.js`,
icons, `data.json`). Hosted on GitHub Pages. All personal data stays in the
user's browser (localStorage); `data.json` updates are merged non-destructively
(only new IDs are adopted).

## Daily feed

`.github/workflows/feed.yml` runs `feed.py` every morning (cron 05:30 UTC)
and on demand. `feed.py` (Python standard library only) reads the source
registry `sources.json`, queries the Bundesagentur für Arbeit Jobsuche
endpoint for each configured search term and location, filters and
de-duplicates, and rewrites `data.json`. Changed files are committed back to
the repository, which republishes the Pages site.

- The BA endpoint is unofficial (used by the official website itself). All
  API calls are isolated in `fetch_ba_jobs()` in `feed.py` so the source can
  be swapped if it changes.
- Sources whose terms/robots have not been cleared stay in `sources.json`
  with `retrievalMethod: manual-link` and are not fetched automatically.
- Run locally: `python3 feed.py` (writes `data.json`, `feed-report.json`,
  updates `lastChecked` in `sources.json`).
