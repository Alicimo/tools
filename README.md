# tools

## Goodreads Choice Awards

Run `python3 -m http.server` from the repository root and open
`http://localhost:8000/goodreads-awards.html`. The bundled JSON contains the
published 2026 nominee vote counts for all 15 categories.

To prepare a snapshot from Goodreads results you have permission to collect,
write the export to a staging path first.

```sh
uv run resources/fetch_goodreads_awards.py --skip-book-details --output /tmp/goodreads-awards-2026.json
```

Review the export, including `complete` and `errors`, then replace
`resources/goodreads-awards-2026.json` with the reviewed snapshot. The viewer
reads the new file on reload. It displays the vote totals published on each
category results page. Omitting `--skip-book-details` also collects book-page
metadata, including synopses.
