# Goodreads Choice Awards

Run all commands from the repository root.

## View results

Run `python3 -m http.server` and open
[the viewer](http://localhost:8000/goodreads-awards.html). The viewer shows
the published 2026 award votes for all 15 categories along with authors,
Goodreads ratings, and expandable synopses when available.

## Refresh the data

To prepare a snapshot from Goodreads results you have permission to collect,
use a staging path. Copy the checked-in snapshot there on the first run to
reuse its existing book details.

```sh
test -f /tmp/goodreads-awards-2026.json || cp resources/goodreads-awards-2026.json /tmp/goodreads-awards-2026.json
uv run resources/fetch_goodreads_awards.py --output /tmp/goodreads-awards-2026.json
```

Rerun with the same output path to refresh award votes and fetch book pages only
for nominees whose details are incomplete or missing. Cached ratings and synopses
keep their original fetch timestamp. Add `--skip-book-details` to skip individual
book-page requests while retaining any cached details.

If Goodreads requests verification or continues rate limiting requests after
retries, the exporter stops and keeps the saved details. A failed category
refresh leaves the existing snapshot intact.

### Optional browser sign-in

For a manual sign-in before a browser-mode run, install Chromium once and start
the exporter in an interactive terminal.

```sh
uv run --with playwright playwright install chromium
uv run --with playwright resources/fetch_goodreads_awards.py --browser --login --output /tmp/goodreads-awards-2026.json
```

Sign in using the browser that opens, then press Enter in the terminal. The
exporter uses the same browser session and closes it when the run ends.

## Review the snapshot

Review the export, including `complete` and `errors`, then replace
`resources/goodreads-awards-2026.json` with the reviewed snapshot. The viewer
reads the new file on reload.
