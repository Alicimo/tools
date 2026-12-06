#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "beautifulsoup4==4.14.3",
#   "requests==2.32.5",
#   "urllib3==2.6.3",
# ]
# ///
"""
Export nominees and their published category vote counts.

Install dependencies:
    pip install requests beautifulsoup4

Run:
    uv run resources/fetch_goodreads_awards.py

Rerun with the same output path to reuse complete book details.

Optional browser mode (renders JavaScript; does not bypass bot checks):
    uv run --with playwright playwright install chromium
    uv run --with playwright resources/fetch_goodreads_awards.py --browser --login

Collects the nominees actually displayed on each category page, which may
differ from the original opening-round nominations.
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


DEFAULT_URL = "https://www.goodreads.com/choiceawards/best-books-2026"
DEFAULT_OUTPUT = Path(__file__).with_name("goodreads-awards-2026.json")
BOOK_TEXT_FIELDS = ("title", "author", "synopsis", "fetched_at")


def now():
    return datetime.now(timezone.utc).isoformat()


def text_at(soup, selector):
    node = soup.select_one(selector)
    return " ".join(node.get_text(" ", strip=True).split()) if node else None


def plain_text(markup):
    """Convert synopsis HTML to text while preserving paragraph breaks."""
    soup = BeautifulSoup(str(markup or ""), "html.parser")
    for node in soup.select("br"):
        node.replace_with("\n")
    for node in soup.select("p, div, li"):
        node.insert_before("\n")
        node.insert_after("\n")
    return "\n\n".join(
        " ".join(line.split())
        for line in soup.get_text().splitlines()
        if line.strip()
    )


def book_id(url):
    match = re.match(r"^/book/show/(\d+)", urlsplit(url).path)
    return match.group(1) if match else None


def walk_json(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_json(child)


def find_categories(html, source_url):
    soup = BeautifulSoup(html, "html.parser")
    match = re.search(r"(\d{4})$", urlsplit(source_url).path.rstrip("/"))
    if not match:
        raise ValueError("The awards URL must end in a four-digit year.")

    categories = {}
    for link in soup.select('a[href*="/choiceawards/"]'):
        url = urlsplit(urljoin(source_url, link["href"]))
        path = url.path.rstrip("/")
        if (
            url.hostname in {"goodreads.com", "www.goodreads.com"}
            and path.endswith("-" + match.group(1))
            and not path.startswith("/choiceawards/best-books-")
        ):
            canonical = "https://www.goodreads.com" + path
            copy = link.select_one(".category__copy")
            name = " ".join((copy or link).get_text(" ", strip=True).split())
            if copy or canonical not in categories:
                categories[canonical] = name.rstrip(" ✓")

    if not categories:
        raise ValueError("No categories found. The page may be blocked or changed.")
    return categories


def parse_votes(text):
    match = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d+)\s+votes?", text or "", re.I)
    return int(match.group(1).replace(",", "")) if match else None


def find_nominees(html, category_url):
    soup = BeautifulSoup(html, "html.parser")
    nominees = {}
    rows = soup.select(".pollAnswer, .pollContents .winner")
    for row in rows:
        winner_header = row.select_one(".gcaWinnerHeader")
        winner = bool(
            winner_header and re.match(r"^winner\b", winner_header.get_text(" ", strip=True), re.I)
        )
        link = row.select_one('a.pollAnswer__bookLink[href], a.winningTitle[href]')
        if not link:
            continue
        url = urlsplit(urljoin(category_url, link["href"]))
        identifier = book_id(url.geturl())
        if url.hostname not in {"goodreads.com", "www.goodreads.com"} or not identifier:
            continue

        nominee = nominees.setdefault(identifier, {
            "book_id": identifier,
            "url": "https://www.goodreads.com" + url.path,
            "label": None,
            "votes": None,
            "rank": None,
            "winner": False,
        })
        cover = link.select_one("img[alt]")
        label = link.get_text(" ", strip=True) or (cover["alt"].strip() if cover else "")
        if label and not nominee["label"]:
            nominee["label"] = label
        nominee["winner"] |= winner
        vote_text = text_at(row, ".gcaWinnerHeader .gcaNumVotes" if winner else ".result")
        votes = parse_votes(vote_text)
        if votes is not None and (nominee["votes"] is None or not winner):
            nominee["votes"] = votes

    if not nominees:
        raise ValueError("No nominees found. The page may be blocked or changed.")
    results = sorted(
        nominees.values(),
        key=lambda entry: (entry["votes"] is None, -(entry["votes"] or 0)),
    )
    if all(entry["votes"] is not None for entry in results):
        rank = previous_votes = None
        for position, entry in enumerate(results, 1):
            if entry["votes"] != previous_votes:
                rank = position
                previous_votes = entry["votes"]
            entry["rank"] = rank
    return results, text_at(soup, "#pollHeadline")


def parse_book(html, url):
    soup = BeautifulSoup(html, "html.parser")
    result = {
        "title": None,
        "author": None,
        "stars": None,
        "ratings_count": None,
        "synopsis": None,
    }

    # Read structured book metadata, avoiding recommendations and reviews.
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or script.get_text())
        except (ValueError, TypeError):
            continue

        for node in walk_json(data):
            types = node.get("@type", [])
            types = [types] if isinstance(types, str) else types
            if not isinstance(types, list) or "Book" not in types:
                continue

            result["title"] = node.get("name")
            authors = node.get("author") or []
            if not isinstance(authors, list):
                authors = [authors]
            names = [
                author.get("name", "") if isinstance(author, dict) else str(author)
                for author in authors
            ]
            result["author"] = ", ".join(name for name in names if name) or None

            rating = node.get("aggregateRating") or {}
            result["stars"] = rating.get("ratingValue")
            result["ratings_count"] = rating.get("ratingCount")
            result["synopsis"] = plain_text(node.get("description")) or None
            break

    # Embedded state can contain the unabridged synopsis.
    script = soup.select_one("script#__NEXT_DATA__")
    if script:
        try:
            data = json.loads(script.string or script.get_text())
        except (ValueError, TypeError):
            data = {}

        for node in walk_json(data):
            if (
                node.get("__typename") == "Book"
                and str(node.get("legacyId")) == book_id(url)
            ):
                description = (node.get("details") or {}).get("description")
                if description:
                    result["synopsis"] = plain_text(description)
                break

    result["title"] = result["title"] or text_at(
        soup, 'h1[data-testid="bookTitle"], #bookTitle'
    )
    if not result["author"]:
        authors = soup.select(
            ".BookPageMetadataSection__contributor .ContributorLink__name, "
            '#bookAuthors .authorName span[itemprop="name"]'
        )
        result["author"] = ", ".join(dict.fromkeys(
            node.get_text(" ", strip=True) for node in authors
        )) or None

    if result["stars"] is None:
        result["stars"] = text_at(
            soup, '.RatingStatistics__rating, [itemprop="ratingValue"]'
        )

    if result["ratings_count"] is None:
        node = soup.select_one(
            '[data-testid="ratingsCount"], meta[itemprop="ratingCount"]'
        )
        if node:
            result["ratings_count"] = (
                node.get("content") or node.get_text(" ", strip=True)
            )

    # CSS-collapsed descriptions usually still contain the full text.
    description = soup.select_one(
        '[data-testid="description"] .Formatted, '
        ".BookPageMetadataSection__description .Formatted"
    )
    if description is None:
        legacy = soup.select("#description > span")
        description = legacy[-1] if legacy else None
    if description is not None:
        result["synopsis"] = plain_text(str(description))

    # Do not use og:description: it is frequently truncated.
    missing = [
        key for key, value in result.items()
        if value is None or value == ""
    ]
    if missing:
        raise ValueError("Missing book fields: " + ", ".join(missing))

    result["stars"] = float(str(result["stars"]).strip())
    count = str(result["ratings_count"])
    if re.search(r"\d\s*[kKmMbB]\b", count):
        raise ValueError("Only an abbreviated ratings count is available: " + count)
    result["ratings_count"] = int(re.sub(r"\D", "", count))

    if not 0 <= result["stars"] <= 5:
        raise ValueError("Star rating outside 0–5.")

    result.update(url=url, book_id=book_id(url), fetched_at=now())
    return result


class ExportPaused(RuntimeError):
    """The source requested a pause in automated fetching."""


def check_access(status, headers, html=""):
    if status == 429:
        retry_after = headers.get("retry-after")
        wait = f" Retry-After: {retry_after}." if retry_after else ""
        raise ExportPaused(f"Goodreads is rate limiting requests.{wait}")
    if (
        status == 202
        or headers.get("x-amzn-waf-action") in {"challenge", "captcha"}
        or "AwsWafIntegration" in html
        or "<title>Just a moment" in html
    ):
        raise ExportPaused("Goodreads requested browser verification.")


class Fetcher:
    def __init__(self, delay, use_browser=False):
        self.delay = delay
        self.last_request = 0.0
        self.browser = self.playwright = None
        self.session = requests.Session()
        self.session.headers["User-Agent"] = (
            "GoodreadsNomineeExporter/1.0 (personal use)"
        )
        retries = Retry(
            total=3,
            backoff_factor=2,
            status_forcelist=[429, 500, 502, 503, 504],
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retries))

        if use_browser:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise RuntimeError(
                    "Browser mode requires: pip install playwright; "
                    "python -m playwright install chromium"
                ) from exc
            self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.launch(headless=False, chromium_sandbox=True)
            self.page = self.browser.new_page()

    def wait_for_login(self):
        self.page.goto("https://www.goodreads.com/user/sign_in",
                       wait_until="domcontentloaded", timeout=60000)
        input("Sign in to Goodreads in the opened browser, then press Enter here to continue. ")

    def get(self, url):
        time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()

        if self.browser:
            response = self.page.goto(
                url, wait_until="domcontentloaded", timeout=60000
            )
            if response:
                check_access(response.status, response.headers, self.page.content())
                if response.status >= 400:
                    raise RuntimeError(f"HTTP {response.status}: {url}")
            self.page.wait_for_selector(
                "h1, .pollContents", state="attached", timeout=60000
            )
            html = self.page.content()
            check_access(None, {}, html)
        else:
            response = self.session.get(url, timeout=45)
            html = response.text
            check_access(response.status_code, response.headers, html)
            response.raise_for_status()

        if not html.strip():
            raise RuntimeError("Goodreads returned an empty page.")
        return html

    def close(self):
        self.session.close()
        if self.browser:
            self.browser.close()
        if self.playwright:
            self.playwright.stop()


def save(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def load_snapshot(path):
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        print(f"Unable to read existing snapshot: {exc}", file=sys.stderr)
        return None
    if isinstance(document, dict) and isinstance(document.get("books"), list):
        return document
    return None


def get_cached_details(snapshot, source_url):
    if not snapshot or snapshot.get("source_url") != source_url:
        return {}
    cached = {}
    for book in snapshot["books"]:
        if not isinstance(book, dict) or not isinstance(book.get("book_id"), str):
            continue
        if not all(
            isinstance(book.get(field), str) and book[field].strip() for field in BOOK_TEXT_FIELDS
        ):
            continue
        stars = book.get("stars")
        ratings_count = book.get("ratings_count")
        if type(stars) not in (int, float) or not 0 <= stars <= 5:
            continue
        if type(ratings_count) is not int or ratings_count < 0:
            continue
        cached[book["book_id"]] = {
            **{field: book[field] for field in BOOK_TEXT_FIELDS},
            "stars": stars,
            "ratings_count": ratings_count,
        }
    return cached


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--delay", type=float, default=2.0)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--login", action="store_true",
                        help="Wait for manual Goodreads sign-in before fetching in browser mode.")
    parser.add_argument("--skip-book-details", action="store_true",
                        help="Use category-page labels and omit separate book-page requests.")
    args = parser.parse_args()
    if args.delay < 0:
        parser.error("--delay must be nonnegative")
    if args.login and not args.browser:
        parser.error("--login requires --browser")
    if args.login and not sys.stdin.isatty():
        parser.error("--login requires an interactive terminal")

    previous_snapshot = load_snapshot(args.output)
    cached_details = get_cached_details(previous_snapshot, args.url)
    can_save = previous_snapshot is None
    document = {
        "source_url": args.url,
        "started_at": now(),
        "complete": False,
        "scope": "Nominees currently displayed on each category page",
        "categories": [],
        "books": [],
        "errors": [],
    }
    fetcher = None
    try:
        fetcher = Fetcher(args.delay, args.browser)
        if args.login:
            fetcher.wait_for_login()
        categories = find_categories(fetcher.get(args.url), args.url)
        all_books = {}

        for url, name in categories.items():
            print(f"Category: {name}", file=sys.stderr, flush=True)
            try:
                nominees, round_name = find_nominees(fetcher.get(url), url)
                results = [
                    {key: nominee[key] for key in ("book_id", "votes", "rank", "winner")}
                    for nominee in nominees
                ]
                document["categories"].append({
                    "name": name,
                    "url": url,
                    "round": round_name,
                    "nominee_count": len(results),
                    "results": results,
                })
                if any(result["votes"] is None for result in results):
                    document["errors"].append({
                        "stage": "category", "url": url, "error": "Some vote counts are unavailable."
                    })
                for nominee in nominees:
                    identifier = nominee["book_id"]
                    if identifier not in all_books:
                        all_books[identifier] = {
                            "book_id": identifier,
                            "url": nominee["url"],
                            "label": nominee["label"],
                            "categories": [],
                            **cached_details.get(identifier, {}),
                        }
                        document["books"].append(all_books[identifier])
                    entry = all_books[identifier]
                    entry["label"] = entry["label"] or nominee["label"]
                    entry["categories"].append(name)
            except ExportPaused:
                raise
            except Exception as exc:
                document["errors"].append({
                    "stage": "category", "url": url, "error": str(exc)
                })

        if previous_snapshot is not None and document["errors"]:
            raise RuntimeError("Category refresh was incomplete.")

        document["discovered_unique_books"] = len(all_books)
        can_save = True
        save(args.output, document)
        reused = len(all_books.keys() & cached_details.keys())
        print(f"Reused details for {reused} of {len(all_books)} books.", file=sys.stderr)
        if not args.skip_book_details:
            pending = [entry for identifier, entry in all_books.items()
                       if identifier not in cached_details]
            for index, entry in enumerate(pending, 1):
                print(
                    f"Book {index}/{len(pending)} without cached details: {entry['url']}",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    entry.update(parse_book(fetcher.get(entry["url"]), entry["url"]))
                except ExportPaused:
                    raise
                except Exception as exc:
                    document["errors"].append({
                        "stage": "book", "url": entry["url"], "error": str(exc)
                    })
                save(args.output, document)

        document["complete"] = bool(all_books) and not document["errors"]
    except KeyboardInterrupt:
        document["errors"].append({
            "stage": "run", "error": "Interrupted by user"
        })
    except Exception as exc:
        document["errors"].append({"stage": "run", "error": str(exc)})
    finally:
        document["finished_at"] = now()
        if fetcher:
            fetcher.close()
        if can_save:
            save(args.output, document)

    if can_save:
        print(
            f"Saved {len(document['books'])} books and "
            f"{len(document['errors'])} errors to {args.output}"
        )
    else:
        print(f"Kept existing snapshot at {args.output}.", file=sys.stderr)
    for error in document["errors"]:
        print(f"{error.get('url', error['stage'])}: {error['error']}", file=sys.stderr)
    return 0 if document["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
