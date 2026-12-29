#!/usr/bin/env python3
"""Build Bookwave's public, matches-only shelf from a private Goodreads export.

Run python3 resources/fetch_bookwave_shelf.py /path/to/goodreads_library_export.csv
Use --rescan to look for new recordings of previously checked books.
"""

import argparse
import csv
import json
import re
import sys
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode


LIBRARIES = ("queerliblib", "stirlinguk", "ak", "elibrarybw")
OUTPUT = Path(__file__).with_name("bookwave-shelf.json")
CACHE = Path.home() / ".cache" / "bookwave" / "matches.json"
CONNECTIONS = threading.local()

# Verified unabridged editions with different titles, subtitles or author credits.
# Key by work so a removed shelf entry cannot be added back by its OverDrive ID.
REVIEWED = {
    ("Bookshops & Bonedust", "Travis Baldree"): ["9582074", "9814285"],
    ("Fire & Blood", "George R.R. Martin"): ["5151862"],
    ("Impossible Creatures", "Katherine Rundell"): ["11529032"],
    ("London Falling", "Patrick Radden Keefe"): ["13098295"],
    ("None of This Is True", "Lisa Jewell"): ["13614822"],
    ("Project Hail Mary", "Andy Weir"): ["8999330"],
    ("Protocols", "Andrew D. Huberman"): ["13641055"],
    ("Rapport", "Martha Wells"): ["13145530"],
    ("Six of Crows", "Leigh Bardugo"): ["4387326"],
    ("The 4-Hour Workweek", "Timothy Ferriss"): ["4596624"],
    ("The Anxious Generation", "Jonathan Haidt"): ["10260501", "9951400"],
    ("The Book of Doors", "Gareth Brown"): ["12118479"],
    ("The Eyes Are the Best Part", "Monika Kim"): ["11987617"],
    ("The Martian Chronicles", "Ray Bradbury"): ["5402139"],
    ("The Measure", "Nikki Erlick"): ["10335089"],
    ("The Midnight Library", "Matt Haig"): ["8700461"],
    ("The Ministry of Time", "Kaliane Bradley"): ["12799596"],
    ("The Murder of Roger Ackroyd", "Agatha Christie"): ["4463344"],
    ("The New Age of Sexism", "Laura Bates"): ["11137469"],
    ("The Score", "C. Thi Nguyen"): ["12087625"],
    ("The Three-Body Problem", "Liu Cixin"): ["2001573"],
    ("We Are All Guilty Here", "Karin Slaughter"): ["11730307"],
    ("We Are Legion (We Are Bob)", "Dennis E. Taylor"): ["4853504"],
}


def read_shelf(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        required = {"Book Id", "Author", "Title", "Date Added", "Exclusive Shelf"}
        if not required.issubset(rows.fieldnames or []):
            raise ValueError("Missing Goodreads export columns")
        shelf = [row for row in rows if row["Exclusive Shelf"] == "to-read"]
    if not shelf or any(
        not (row["Book Id"] or "").isdigit() or not row["Title"] or not row["Author"]
        for row in shelf
    ):
        raise ValueError("Empty or invalid To Read shelf. Previous snapshot unchanged.")
    return sorted(shelf, key=lambda row: row["Date Added"], reverse=True)


def normalize(value):
    text = unicodedata.normalize("NFKD", value.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c) and c not in "'’")
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def main_title(value):
    title = re.sub(r"\s*\([^()]*?(?:#\d+(?:\.\d+)?|Book \d+|Edition|Series)\)\s*$",
                   "", value, flags=re.I)
    return title.partition(": ")[0].strip()


def same_author(left, right):
    a, b = normalize(left).split(), normalize(right).split()
    if not a or not b:
        return False
    if a == b or (a[-1] == b[-1] and "".join(a[:-1]) == "".join(b[:-1])):
        return True
    # Allow missing middle initials, but never accept a surname alone.
    if min(len(a), len(b)) != 2 or a[0] != b[0] or a[-1] != b[-1]:
        return False
    return all(len(word) == 1 for word in a[1:-1] + b[1:-1])


def reviewed_ids(row):
    return REVIEWED.get((main_title(row["Title"]), " ".join(row["Author"].split())), ())


def matches(row, item, ids=()):
    if (item.get("type", {}).get("id") != "audiobook" or not item.get("id")
            or item.get("isOwned") is False):
        return False
    if ids:
        return str(item["id"]) in ids and item.get("edition") == "Unabridged"
    title = row["Title"]
    main = main_title(title)
    series = item.get("detailedSeries") or {}
    series_name = series.get("seriesName") or item.get("series")
    # A trailing parenthesis can be part of the title. Only drop a known series.
    titles = {normalize(main)}
    suffix = re.search(r"\s+\(([^()]*)\)$", main)
    if series_name and suffix and normalize(suffix[1]) == normalize(series_name):
        titles.add(normalize(main[:suffix.start()]))
    if normalize(main_title(item["title"])) not in titles:
        return False
    order = re.search(r"#(\d+(?:\.\d+)?)", title)
    position = series.get("readingOrder")
    if order and position is not None:
        try:
            if float(order[1]) != float(position):
                return False
        except ValueError:
            return False
    subtitle = title.partition(": ")[2]
    other = item["title"].partition(": ")[2] or item.get("subtitle")
    if subtitle and other and normalize(subtitle) != normalize(other):
        return False
    return any(same_author(row["Author"], creator["name"])
               for creator in item.get("creators", []) if creator["role"] == "Author")


def metadata(item):
    # Explicit public fields only. Never copy a CSV row or live holdings.
    series = item.get("detailedSeries") or {}
    covers = item.get("covers") or {}
    cover = covers.get("cover150Wide") or covers.get("cover300Wide") or {}
    creators = item.get("creators", [])
    result = {
        "id": str(item["id"]), "title": item["title"], "subtitle": item.get("subtitle"),
        "authors": [c["name"] for c in creators if c["role"] == "Author"],
        "narrators": [c["name"] for c in creators if c["role"] == "Narrator"],
        "edition": item.get("edition"),
        "series": series.get("seriesName") or item.get("series"),
        "position": series.get("readingOrder"),
        "duration": next((f["duration"] for f in item["formats"] if f.get("duration")), None),
        "cover": cover.get("href"), "publisher": (item.get("publisher") or {}).get("name"),
        "published": (item.get("publishDate") or "")[:10],
    }
    for field in ("subjects", "languages"):
        result[field] = [{"id": str(x["id"]), "name": x["name"]} for x in item.get(field, [])]
    return {k: v for k, v in result.items() if v is not None and v != ""}


def request(path):
    for attempt in range(3):
        if not hasattr(CONNECTIONS, "api"):
            CONNECTIONS.api = HTTPSConnection("thunder.api.overdrive.com", timeout=12)
        api = CONNECTIONS.api
        try:
            api.request("GET", path)
            response = api.getresponse()
            body = response.read()
            if response.status == 200:
                return json.loads(body)
            if response.status == 429:
                raise RuntimeError("Rate limited. Pause before running again.")
            if response.status not in (500, 502, 503, 504):
                raise RuntimeError(f"Catalogue returned HTTP {response.status}")
        except (OSError, HTTPException, json.JSONDecodeError):
            api.close()
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise RuntimeError("Catalogue request failed after three attempts")


def search(key, *, row=None, ids=()):
    params = dict(mediaTypes="audiobook", includeFacets="true")
    if ids:
        params.update(titleIds=",".join(ids), perPage=len(ids))
    else:
        params.update(query=main_title(row["Title"]), perPage=12, sortBy="relevance")
    path = f"/v2/libraries/{key}/media?"
    # Bound broad searches, such as a single-word title, to two relevance pages.
    for page in (1, 2):
        query = urlencode(dict(params, page=page))
        data = request(path + query)
        hits = [metadata(i) for i in data["items"] if matches(row, i, ids)]
        if hits:
            # Audience is a search facet, not a field on the individual recordings.
            levels = data["facets"]["maturityLevels"]["items"]
            for level in levels:
                if len(levels) == 1:
                    hits_for_level = hits
                else:
                    narrowed = request(path + urlencode(dict(params, maturityLevel=level["id"],
                                                             perPage=params["perPage"] * 2,
                                                             includeFacets="false")))
                    level_ids = {str(item["id"]) for item in narrowed["items"]}
                    hits_for_level = [hit for hit in hits if hit["id"] in level_ids]
                for hit in hits_for_level:
                    hit["audience"] = level["id"]
                if all("audience" in hit for hit in hits):
                    break
            return hits
        if not data.get("links", {}).get("next"):
            break
    return []


def add_reviewed(shelf, cache):
    # Revisit cached misses by exact ID without repeating any title searches.
    missing = {}
    for row in shelf:
        hits = cache[row["Book Id"]]
        known = {hit["id"] for hit in hits}
        for edition_id in reviewed_ids(row):
            if edition_id not in known:
                missing.setdefault(edition_id, []).append(hits)
    ids = list(missing)
    for start in range(0, len(ids), 25):
        batch = ids[start:start + 25]
        for key in LIBRARIES:
            for hit in search(key, ids=batch):
                for hits in missing.pop(hit["id"], []):
                    hits.append(hit)
    if missing:
        print(f"{len(missing)} reviewed editions missing from the selected libraries", file=sys.stderr)


def write_json(path, data, private=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if not private:
            temp.chmod(0o644)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def build(args):
    shelf = read_shelf(args.csv)
    if args.csv.resolve() in (args.output.resolve(), args.cache.resolve()):
        raise ValueError("The export must be separate from the output and cache")
    cache_path = args.cache.resolve()
    if cache_path.is_relative_to(OUTPUT.resolve().parents[1]) or cache_path == args.output.resolve():
        raise ValueError("Keep the private cache outside the repository and separate from the output")
    cache = {}
    if args.cache.exists() and not args.rescan:
        saved = json.loads(args.cache.read_text(encoding="utf-8"))
        if saved.get("version") == 1 and saved["libraries"] == list(LIBRARIES):
            cache = saved["matches"]
    ids = {row["Book Id"] for row in shelf}
    cache = {key: value for key, value in cache.items() if key in ids}
    todo = [row for row in shelf if row["Book Id"] not in cache]
    print(f"{len(shelf)} To Read, {len(cache)} cached, {len(todo)} to search", flush=True)

    def checkpoint():
        data = {"version": 1, "libraries": LIBRARIES, "matches": cache}
        write_json(args.cache, data, private=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for index, row in enumerate(todo, 1):
            hits = pool.map(lambda key: search(key, row=row), LIBRARIES)
            cache[row["Book Id"]] = list({i["id"]: i for group in hits for i in group}.values())
            if index % 10 == 0:
                checkpoint()
                print(f"Checked {index}/{len(todo)}", flush=True)
    add_reviewed(shelf, cache)
    checkpoint()
    # List order preserves recency without publishing dates or Goodreads IDs.
    groups = [cache[row["Book Id"]] for row in shelf if cache[row["Book Id"]]]
    editions = {item["id"]: item for group in groups for item in group}
    write_json(args.output, list(editions.values()))
    print(f"{len(groups)} matched books, {len(editions)} editions written to {args.output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--cache", type=Path, default=CACHE, help="Private cache outside the repository")
    parser.add_argument("--rescan", action="store_true", help="Ignore previously cached matches and misses")
    try:
        build(parser.parse_args())
    except (OSError, RuntimeError, KeyError, ValueError, csv.Error) as error:
        sys.exit(f"Shelf generation failed: {error}")
