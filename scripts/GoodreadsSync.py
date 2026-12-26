import argparse
import csv
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import GoodreadsConfig as config
from GoodreadsUtils import (
    ensure_dir,
    read_json,
    sanitize_text,
    strip_html_tags,
    utc_now_iso,
    validate_book,
    validate_snapshot,
    write_json,
)


SECTION_DEFINITIONS = [
    {
        "id": "currently_reading",
        "enabled_attr": "SHOW_CURRENTLY_READING_SECTION",
        "title_attr": "VISUAL_CURRENTLY_READING_TITLE",
        "shelf_attr": "CURRENTLY_READING_SHELF",
        "limit_attr": "CURRENTLY_READING_LIMIT",
    },
    {
        "id": "want_to_read",
        "enabled_attr": "SHOW_WANT_TO_READ_SECTION",
        "title_attr": "VISUAL_WANT_TO_READ_TITLE",
        "shelf_attr": "WANT_TO_READ_SHELF",
        "limit_attr": "WANT_TO_READ_LIMIT",
    },
    {
        "id": "recent_read",
        "enabled_attr": "SHOW_RECENT_READ_SECTION",
        "title_attr": "VISUAL_RECENT_READ_TITLE",
        "shelf_attr": "RECENT_READ_SHELF",
        "limit_attr": "RECENT_READ_LIMIT",
    },
]


def resolve_section_limit(section_name: str) -> int:
    if config.USE_GLOBAL_SECTION_LIMIT:
        return config.GLOBAL_SECTION_LIMIT

    for section_def in SECTION_DEFINITIONS:
        if section_def["id"] == section_name:
            return int(getattr(config, section_def["limit_attr"]))

    return config.GLOBAL_SECTION_LIMIT


def get_section_config(section_def: dict[str, str]) -> dict[str, Any]:
    section_id = section_def["id"]
    return {
        "id": section_id,
        "enabled": bool(getattr(config, section_def["enabled_attr"], False)),
        "title": str(getattr(config, section_def["title_attr"])),
        "shelf": str(getattr(config, section_def["shelf_attr"])),
        "limit": resolve_section_limit(section_id),
    }


def build_rss_url(shelf: str) -> str:
    return config.GOODREADS_RSS_URL_TEMPLATE.format(
        user_id=config.GOODREADS_USER_ID,
        shelf=shelf,
    )


def http_get(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": config.USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.8",
        },
        method="GET",
    )

    with urllib.request.urlopen(request, timeout=config.REQUEST_TIMEOUT) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def extract_cover_from_description(description: str) -> str:
    if not description:
        return ""

    patterns = [
        r'<img[^>]+src="([^"]+)"',
        r"<img[^>]+src='([^']+)'",
    ]

    for pattern in patterns:
        match = re.search(pattern, description, re.IGNORECASE)
        if match:
            return match.group(1).strip()

    return ""


def extract_author_from_description(description: str) -> str:
    if not description:
        return ""

    patterns = [
        r"by\s+([^<\n\r]+)",
        r"author:\s*([^<\n\r]+)",
    ]

    for pattern in patterns:
        match = re.search(pattern, description, re.IGNORECASE)
        if match:
            author = sanitize_text(match.group(1))
            if author:
                return author

    return ""


def extract_summary_from_description(description: str) -> str:
    if not description:
        return ""

    text = re.sub(r"<img[^>]*>", " ", description, flags=re.IGNORECASE)
    text = re.sub(
        r"</?(br|p|div|span|a|b|strong|em|i)[^>]*>",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = strip_html_tags(text)
    text = sanitize_text(text)

    noise_patterns = [
        r"^rated.*?$",
        r"^is currently reading.*?$",
        r"^added.*?$",
        r"^reviewed.*?$",
        r"^by\s+[^.]+",
    ]

    for pattern in noise_patterns:
        text = re.sub(pattern, " ", text, flags=re.IGNORECASE)

    text = sanitize_text(text)

    if len(text) < 20:
        return ""

    return text


def parse_rss_items(xml_text: str) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text)
    channel = root.find("channel")

    if channel is None:
        return []

    books: list[dict[str, Any]] = []

    for item in channel.findall("item"):
        title = sanitize_text(item.findtext("title", default=""))
        link = sanitize_text(item.findtext("link", default=""))
        description_raw = item.findtext("description", default="") or ""

        author = ""
        for tag in (
            "author_name",
            "creator",
            "{http://purl.org/dc/elements/1.1/}creator",
            "author",
        ):
            value = sanitize_text(item.findtext(tag, default=""))
            if value:
                author = value
                break

        if not author:
            author = extract_author_from_description(description_raw)

        books.append(
            {
                "title": title,
                "author": author,
                "link": link,
                "cover": extract_cover_from_description(description_raw),
                "summary": extract_summary_from_description(description_raw),
                "guid": sanitize_text(item.findtext("guid", default="")),
                "pub_date": sanitize_text(item.findtext("pubDate", default="")),
            }
        )

    return books


def normalize_books(books: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for book in books:
        cleaned = {
            "title": sanitize_text(book.get("title", "")),
            "author": sanitize_text(book.get("author", "")),
            "link": sanitize_text(book.get("link", "")),
            "cover": sanitize_text(book.get("cover", "")),
            "summary": sanitize_text(book.get("summary", "")),
            "guid": sanitize_text(book.get("guid", "")),
            "pub_date": sanitize_text(book.get("pub_date", "")),
        }

        if not validate_book(
            cleaned,
            allow_empty_cover=config.ALLOW_EMPTY_COVER,
            allow_empty_link=config.ALLOW_EMPTY_LINK,
            allow_empty_author=config.ALLOW_EMPTY_AUTHOR,
        ):
            continue

        key = (
            cleaned["title"].lower(),
            cleaned["author"].lower(),
            cleaned["link"].lower(),
        )
        if key in seen:
            continue
        seen.add(key)

        normalized.append(cleaned)

        if len(normalized) >= limit:
            break

    return normalized


def fetch_section(section_name: str, shelf: str) -> dict[str, Any]:
    limit = resolve_section_limit(section_name)
    url = build_rss_url(shelf)
    xml_text = http_get(url)
    parsed_items = parse_rss_items(xml_text)
    if config.STRICT_VALIDATION:
        unique = normalize_books(parsed_items, max(len(parsed_items), 1))
        valid, reason = validate_snapshot(
            parsed_items, config.MIN_VALID_BOOKS_PER_SECTION, config.MAX_DUPLICATE_RATIO
        )
        if not valid or len(unique) < config.MIN_VALID_BOOKS_PER_SECTION:
            raise ValueError(f"{section_name}: {reason if not valid else 'too_few_valid_books'}")
    books = normalize_books(parsed_items, limit)

    return {
        "shelf": shelf,
        "source_url": url,
        "limit": limit,
        "item_count": len(books),
        "books": books,
    }


def build_empty_sections_snapshot() -> dict[str, Any]:
    sections: dict[str, Any] = {}

    for section_def in SECTION_DEFINITIONS:
        section_cfg = get_section_config(section_def)
        sections[section_cfg["id"]] = {
            "enabled": section_cfg["enabled"],
            "title": section_cfg["title"],
            "shelf": section_cfg["shelf"],
            "source_url": "",
            "limit": section_cfg["limit"],
            "item_count": 0,
            "books": [],
        }

    return sections


def build_failure_snapshot(previous_cache: dict[str, Any] | None, error_message: str) -> dict[str, Any]:
    if previous_cache and config.USE_CACHE_FALLBACK and config.PRESERVE_LAST_GOOD_SNAPSHOT:
        cache = previous_cache
        meta = cache.setdefault("meta", {})
        meta["status"] = "source_unavailable_using_cache"
        meta["fetch_mode"] = "cache"
        meta["last_attempted_sync"] = utc_now_iso()
        meta["error_message"] = error_message
        return cache

    return {
        "meta": {
            "source": config.SOURCE_LABEL,
            "status": "source_unavailable_no_cache",
            "fetch_mode": "none",
            "last_attempted_sync": utc_now_iso(),
            "last_successful_sync": "",
            "error_message": error_message,
        },
        "sections": build_empty_sections_snapshot(),
    }


def valid_cached_snapshot(snapshot: Any) -> bool:
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("meta"), dict):
        return False
    sections = snapshot.get("sections")
    if not isinstance(sections, dict):
        return False
    if not snapshot["meta"].get("last_successful_sync"):
        return False
    found = False
    for section_def in SECTION_DEFINITIONS:
        section = sections.get(section_def["id"])
        if not isinstance(section, dict):
            return False
        books = section.get("books")
        if not isinstance(books, list):
            return False
        if any(not isinstance(book, dict) or not validate_book(
            book, allow_empty_cover=True, allow_empty_link=False, allow_empty_author=False
        ) for book in books):
            return False
        found = found or bool(books)
    return found


def use_cached_snapshot(previous_cache: Any) -> int:
    # No upstream request: preserve the original data/sync timestamps and books.
    if not config.USE_CACHE_FALLBACK or not config.PRESERVE_LAST_GOOD_SNAPSHOT:
        print("Goodreads RSS disabled; cache fallback is disabled.", file=sys.stderr)
        return 1
    if not valid_cached_snapshot(previous_cache):
        print("Goodreads cache missing or invalid; leaving README unchanged.", file=sys.stderr)
        return 1

    meta = previous_cache["meta"]
    is_csv = meta.get("source") == "goodreads_csv"
    meta["status"] = "csv_snapshot" if is_csv else "rss_retired_using_cache"
    meta["fetch_mode"] = "cache"
    meta["error_message"] = "" if is_csv else "Goodreads retired RSS feeds in October 2026."
    write_json(config.CACHE_PATH, previous_cache,
               indent=config.JSON_INDENT, sort_keys=config.JSON_SORT_KEYS)
    print("Goodreads: valid saved snapshot retained; no RSS request made.")
    return 0


def import_csv_snapshot(path: Path, previous_cache: Any) -> int:
    """Import the official Goodreads export; never publish its raw CSV/reviews."""
    required = {"Book Id", "Title", "Author", "Exclusive Shelf", "Date Added", "Date Read"}
    sections = build_empty_sections_snapshot()
    shelf_map = {section["shelf"]: key for key, section in sections.items()}
    pending = {key: [] for key in sections}
    old_covers = {}
    if valid_cached_snapshot(previous_cache):
        for section in previous_cache["sections"].values():
            for book in section.get("books", []):
                old_covers[(book.get("title", "").casefold(), book.get("author", "").casefold())] = book.get("cover", "")

    try:
        with path.open(encoding="utf-8-sig", newline="") as source:
            reader = csv.DictReader(source)
            if not required.issubset(set(reader.fieldnames or [])):
                raise ValueError("not an official Goodreads CSV (missing required columns)")
            for row in reader:
                if None in row or any(row.get(column) is None for column in required):
                    raise ValueError("malformed or truncated CSV row")
                shelf = (row.get("Exclusive Shelf") or "").strip()
                section_id = shelf_map.get(shelf)
                if section_id is None:
                    continue
                title = sanitize_text(row["Title"])
                author = sanitize_text(row["Author"])
                book_id = row["Book Id"].strip()
                if not (title and author and book_id.isdecimal()):
                    raise ValueError(f"invalid Goodreads book in {shelf}")
                date = (row["Date Read"] if shelf == config.RECENT_READ_SHELF else "") or row["Date Added"]
                link = f"https://www.goodreads.com/book/show/{book_id}"
                pending[section_id].append({
                    "title": title, "author": author, "link": link,
                    "cover": old_covers.get((title.casefold(), author.casefold()), ""),
                    "summary": "", "guid": link, "pub_date": date,
                })
        if not any(pending.values()):
            raise ValueError("CSV contains no supported shelf records")
        for section_id, section in sections.items():
            records = sorted(pending[section_id], key=lambda book: book["pub_date"], reverse=True)
            books = normalize_books(records, section["limit"])
            if records and not books:
                raise ValueError(f"{section_id}: no valid books")
            section["books"] = books
            section["item_count"] = len(books)
            section["source_url"] = ""
        now = utc_now_iso()
        snapshot = {
            "meta": {
                "source": "goodreads_csv", "status": "csv_snapshot",
                "fetch_mode": "cache", "last_attempted_sync": "",
                "last_successful_sync": now, "error_message": "",
            },
            "sections": sections,
        }
        if not valid_cached_snapshot(snapshot):
            raise ValueError("CSV snapshot validation failed")
        write_json(config.CACHE_PATH, snapshot, indent=config.JSON_INDENT,
                   sort_keys=config.JSON_SORT_KEYS)
        print("Goodreads official CSV imported successfully.")
        return 0
    except (OSError, csv.Error, ValueError) as exc:
        print(f"Goodreads CSV import rejected; prior snapshot retained: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Goodreads shelf snapshot sync")
    parser.add_argument("--csv", type=Path, help="Import a local official Goodreads export")
    args = parser.parse_args()
    ensure_dir(config.DATA_DIR)
    previous_cache = read_json(config.CACHE_PATH)
    if args.csv is not None:
        return import_csv_snapshot(args.csv, previous_cache)
    if not config.GOODREADS_RSS_ENABLED:
        return use_cached_snapshot(previous_cache)

    if not str(config.GOODREADS_USER_ID).strip():
        print("ERROR: Goodreads user id is not configured.", file=sys.stderr)
        return 1

    try:
        sections: dict[str, Any] = {}

        for section_def in SECTION_DEFINITIONS:
            section_cfg = get_section_config(section_def)
            section_id = section_cfg["id"]

            if section_cfg["enabled"]:
                fetched = fetch_section(
                    section_name=section_id,
                    shelf=section_cfg["shelf"],
                )
                sections[section_id] = {
                    "enabled": True,
                    "title": section_cfg["title"],
                    **fetched,
                }
            else:
                sections[section_id] = {
                    "enabled": False,
                    "title": section_cfg["title"],
                    "shelf": section_cfg["shelf"],
                    "source_url": "",
                    "limit": section_cfg["limit"],
                    "item_count": 0,
                    "books": [],
                }

        valid_count = 0
        required_enabled_sections = 0

        for section in sections.values():
            if section["enabled"]:
                required_enabled_sections += 1
                if section["item_count"] >= config.MIN_VALID_BOOKS_PER_SECTION:
                    valid_count += 1

        if config.STRICT_VALIDATION and required_enabled_sections > 0 and valid_count != required_enabled_sections:
            if not valid_cached_snapshot(previous_cache):
                print("Invalid Goodreads response and no valid cache; README retained.", file=sys.stderr)
                return 1
            snapshot = build_failure_snapshot(
                previous_cache,
                "one_or_more_enabled_sections_invalid_or_empty",
            )
            write_json(
                config.CACHE_PATH,
                snapshot,
                indent=config.JSON_INDENT,
                sort_keys=config.JSON_SORT_KEYS,
            )
            print("Goodreads sync fallback: one or more enabled sections invalid or empty.")
            return 0

        previous_success = ""
        if previous_cache:
            previous_success = str(
                previous_cache.get("meta", {}).get("last_successful_sync", "")
            ).strip()

        now_utc = utc_now_iso()

        snapshot = {
            "meta": {
                "source": config.SOURCE_LABEL,
                "status": "ok",
                "fetch_mode": "network",
                "last_attempted_sync": now_utc,
                "last_successful_sync": now_utc or previous_success,
                "error_message": "",
            },
            "sections": sections,
        }

        write_json(
            config.CACHE_PATH,
            snapshot,
            indent=config.JSON_INDENT,
            sort_keys=config.JSON_SORT_KEYS,
        )
        print("Goodreads sync OK.")
        return 0

    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        TimeoutError,
        ET.ParseError,
        ValueError,
    ) as exc:
        if not valid_cached_snapshot(previous_cache):
            print(f"Goodreads source failed, no valid cache; leaving README unchanged: {exc}", file=sys.stderr)
            return 1
        snapshot = build_failure_snapshot(previous_cache, str(exc))
        write_json(
            config.CACHE_PATH,
            snapshot,
            indent=config.JSON_INDENT,
            sort_keys=config.JSON_SORT_KEYS,
        )
        print(f"Goodreads sync fallback due to fetch/parse error: {exc}")
        return 0

    except Exception as exc:
        print(f"Unexpected error in GoodreadsSync.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
