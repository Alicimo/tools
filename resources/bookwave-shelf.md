# Bookwave To Read shelf

The **To read** toggle uses a shared snapshot of matched audiobooks. Anyone
with access to the site can read that snapshot. Keep the Goodreads CSV and
the private matching cache outside the repository.

## Refresh the shelf

Run from the repository root with Python 3.9 or later.

```sh
python3 resources/fetch_bookwave_shelf.py /path/to/goodreads_library_export.csv
```

The script selects the exclusive `to-read` shelf. It sends title queries to
OverDrive for the four libraries in `LIBRARIES`, then compares titles, authors,
subtitles and series numbers locally. It checks up to two pages of results
per library and skips uncertain matches.

For verified translations and other editions with different catalogue details,
`REVIEWED` maps the original title and author to specific OverDrive IDs.
The script looks up missing IDs in batches and adds only unabridged audiobooks
for books still on the shelf. This also runs after a full rescan.

The script remembers matches and misses by Goodreads book ID in
`~/.cache/bookwave/matches.json`. A later export only triggers title searches
for new Goodreads IDs. Removed books disappear from the snapshot.
Use `--rescan` to find new recordings or revisit missed titles. If a request
fails, rerun the normal command to resume from the last checkpoint.
The published file changes only after a complete run.

## Check the snapshot

Regenerate a separate file from the same export and compare it with the first
run. With a warm cache, the script should report zero searches.

```sh
python3 resources/fetch_bookwave_shelf.py /path/to/goodreads_library_export.csv --output /tmp/bookwave-check.json
cmp resources/bookwave-shelf.json /tmp/bookwave-check.json
```

Review `resources/bookwave-shelf.json` before publishing. It contains public
OverDrive metadata in Goodreads addition order, newest first. It omits
Goodreads IDs, shelf dates, ratings, reviews, notes and unmatched books.

Serve the repository with `python3 -m http.server` and open
[Bookwave](http://localhost:8000/bookwave.html). Enable **To read** and reload.
Bookwave remembers the toggle and loads the snapshot on startup when enabled.
The browser checks up to 50 edition IDs per request at each selected library.
Adding a library in Bookwave checks the known IDs there. To discover editions
unique to another library, include it in the script's `LIBRARIES` and regenerate.

The displayed count is for recordings. Different narrators or languages can
produce multiple rows for one book. Turn off **Available now** and select
**All languages** to include waitlisted and non-English recordings.
