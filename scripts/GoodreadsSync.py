import argparse
import csv
import re
import sys
import urllib.error
import urllib.request
import urllib.parse
from html.parser import HTMLParser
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


def decode_widget_markup(payload: str) -> str:
    # The official widget serves HTML in a JavaScript string. Decode only that
    # string; never evaluate remote JavaScript.
    match = re.search(r"""\bvar\s+widget_code\s*=\s*(?:"((?:\\[\s\S]|[^"\\])*)"|'((?:\\[\s\S]|[^'\\])*)')""", payload)
    if not match:
        raise ValueError("missing Goodreads widget_code")
    escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v"}

    def decode(match: re.Match) -> str:
        value = match.group(1)
        if value.startswith(("u", "x")) and len(value) > 1:
            return chr(int(value[1:], 16))
        return escapes.get(value, value)

    return re.sub(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|[\s\S])", decode, match.group(1) if match.group(1) is not None else match.group(2))


class ShelfWidgetParser(HTMLParser):
    def __init__(self, widget_id: str):
        super().__init__(convert_charrefs=True)
        self.widget_id = widget_id
        self.divs: list[set[str]] = []
        self.books: list[dict[str, Any]] = []
        self.headers: list[str] = []
        self.current: dict[str, Any] | None = None
        self.container_closed = False

    def in_class(self, name: str) -> bool:
        target = f"gr_custom_{name}_{self.widget_id}"
        return any(target in classes for classes in self.divs)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = set((values.get("class") or "").split())
        if tag == "div":
            self.divs.append(classes)
            if f"gr_custom_each_container_{self.widget_id}" in classes:
                if self.current is not None:
                    raise ValueError("nested Goodreads book records")
                self.current = {"title": "", "author": "", "link": "", "cover": "",
                                "summary": "", "guid": "", "pub_date": ""}
        if tag == "a":
            href = values.get("href") or ""
            if "/review/list/" in href:
                self.headers.append(href)
            if self.current is not None and self.in_class("title"):
                self.current["link"] = href
        if tag == "img" and self.current is not None and self.in_class("book_container"):
            self.current["cover"] = values.get("src") or ""

    def handle_data(self, data: str) -> None:
        if self.current is None:
            return
        if self.in_class("title"):
            self.current["title"] += data
        elif self.in_class("author"):
            self.current["author"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag != "div" or not self.divs:
            return
        classes = self.divs.pop()
        if f"gr_custom_each_container_{self.widget_id}" in classes:
            if self.current is None:
                raise ValueError("incomplete Goodreads book record")
            book = self.current
            book["title"] = sanitize_text(book["title"])
            book["author"] = re.sub(r"^by\s+", "", sanitize_text(book["author"]), flags=re.I)
            link = urllib.parse.urlsplit(book["link"])
            if (link.scheme == "https" and link.hostname in {"goodreads.com", "www.goodreads.com"}
                    and re.fullmatch(r"/(?:review|book)/show/\d+(?:[.\-][^/?#]*)?", link.path)):
                book["link"] = "https://www.goodreads.com" + link.path
            else:
                book["link"] = ""
            book["guid"] = book["link"]
            cover = urllib.parse.urlsplit(book["cover"])
            if cover.scheme != "https" or cover.hostname not in {
                "i.gr-assets.com", "s.gr-assets.com", "images.gr-assets.com",
                "m.media-amazon.com"
            }:
                book["cover"] = ""
            self.books.append(book)
            self.current = None
        if f"gr_custom_container_{self.widget_id}" in classes:
            self.container_closed = True


def build_widget_url(section_name: str, shelf: str, limit: int) -> tuple[str, str]:
    # The title in the path and the per-shelf widget ID must both be distinct;
    # some caches incorrectly serve another shelf for ambiguous widget URLs.
    position = {"currently_reading": 1, "want_to_read": 2, "recent_read": 3}[section_name]
    user_id = str(config.GOODREADS_USER_ID)
    if not user_id.isdecimal() or not 1 <= limit <= 100:
        raise ValueError("widget requires a numeric Goodreads ID and a limit from 1 to 100")
    widget_id = f"{user_id}{position}"
    title = urllib.parse.quote(f"{config.GOODREADS_WIDGET_TITLE_PREFIX}: {shelf}", safe="")
    sort = {"currently_reading": config.GOODREADS_WIDGET_SORT_READING,
            "want_to_read": config.GOODREADS_WIDGET_SORT_WANT,
            "recent_read": config.GOODREADS_WIDGET_SORT_READ}[section_name]
    params = {
        "cover_position": "left", "cover_size": "small", "num_books": limit,
        "order": "d", "shelf": shelf, "show_author": 1, "show_cover": 1,
        "show_rating": 0, "show_review": 0, "show_tags": 0, "show_title": 1,
        "sort": sort, "widget_bg_color": "FFFFFF", "widget_bg_transparent": "true",
        "widget_border_width": "none", "widget_id": widget_id,
        "widget_text_color": "000000", "widget_title_size": "medium", "widget_width": "medium",
    }
    return (config.GOODREADS_WIDGET_URL_TEMPLATE.format(user_id=user_id, title=title)
            + "?" + urllib.parse.urlencode(params), widget_id)


def parse_widget_books(payload: str, shelf: str, widget_id: str, limit: int) -> list[dict[str, Any]]:
    parser = ShelfWidgetParser(widget_id)
    parser.feed(decode_widget_markup(payload))
    parser.close()
    user_id = str(config.GOODREADS_USER_ID)
    verified = False
    for href in parser.headers:
        url = urllib.parse.urlsplit(href)
        if (url.scheme == "https" and url.hostname in {"goodreads.com", "www.goodreads.com"}
                and re.match(rf"^/review/list/{re.escape(user_id)}(?:-|$)", url.path)
                and urllib.parse.parse_qs(url.query).get("shelf") == [shelf]):
            verified = True
    if not verified:
        raise ValueError("widget header does not match the requested user and shelf")
    if not parser.container_closed or parser.current is not None or parser.divs:
        raise ValueError("widget response is incomplete")
    if not parser.books:
        raise ValueError("widget returned no identifiable books; previous valid data retained")
    if config.STRICT_VALIDATION and any(not validate_book(
        book, allow_empty_cover=config.ALLOW_EMPTY_COVER,
        allow_empty_link=config.ALLOW_EMPTY_LINK, allow_empty_author=config.ALLOW_EMPTY_AUTHOR,
    ) for book in parser.books):
        raise ValueError("widget returned incomplete book records")
    valid, reason = validate_snapshot(
        parser.books, config.MIN_VALID_BOOKS_PER_SECTION, config.MAX_DUPLICATE_RATIO
    )
    if not valid:
        raise ValueError(reason)
    books = normalize_books(parser.books, limit)
    if len(books) < config.MIN_VALID_BOOKS_PER_SECTION:
        raise ValueError("not enough valid widget records")
    return books


def fetch_widget_section(section_name: str, shelf: str, limit: int) -> dict[str, Any]:
    url, widget_id = build_widget_url(section_name, shelf, limit)
    request = urllib.request.Request(url, headers={
        "User-Agent": config.USER_AGENT,
        "Accept": "application/javascript, text/javascript, text/html;q=0.9",
    })
    with urllib.request.urlopen(request, timeout=config.REQUEST_TIMEOUT) as response:
        final = urllib.parse.urlsplit(response.geturl())
        if final.scheme != "https" or final.hostname not in {"www.goodreads.com", "goodreads.com"}:
            raise ValueError("unexpected widget redirect")
        maximum = config.GOODREADS_WIDGET_MAX_RESPONSE_BYTES
        body = response.read(maximum + 1)
        if len(body) > maximum:
            raise ValueError("widget response exceeds size limit")
        payload = body.decode(response.headers.get_content_charset() or "utf-8")
    books = parse_widget_books(payload, shelf, widget_id, limit)
    return {"shelf": shelf, "source_url": url, "limit": limit,
            "item_count": len(books), "books": books}


def sync_widget_snapshot(previous_cache: Any) -> int:
    # A bad or missing response affects only its own shelf.
    previous = previous_cache if valid_cached_snapshot(previous_cache) else {}
    previous_meta = previous.get("meta", {})
    previous_sections = previous.get("sections", {})
    sections = {}
    failures = []
    successes = 0
    enabled = 0
    now = utc_now_iso()
    for definition in SECTION_DEFINITIONS:
        cfg = get_section_config(definition)
        key = cfg["id"]
        old = previous_sections.get(key, {})
        if not cfg["enabled"]:
            sections[key] = {**old, "enabled": False, "title": cfg["title"],
                             "shelf": cfg["shelf"], "limit": cfg["limit"],
                             "books": old.get("books", []), "item_count": len(old.get("books", []))}
            continue
        enabled += 1
        try:
            fresh = fetch_widget_section(key, cfg["shelf"], cfg["limit"])
            # Keep previously known metadata for matching review IDs; the
            # widget does not publish the date of each individual review.
            def identity(book: dict[str, Any]) -> str:
                return urllib.parse.urlsplit(book.get("link", "")).path
            old_by_id = {identity(book): book for book in old.get("books", []) if identity(book)}
            for book in fresh["books"]:
                prior = old_by_id.get(identity(book), {})
                for field in ("summary", "pub_date"):
                    book[field] = prior.get(field, "")
            sections[key] = {"enabled": True, "title": cfg["title"], **fresh,
                             "source": "goodreads_widget", "fetch_mode": "network",
                             "last_successful_sync": utc_now_iso()}
            successes += 1
            print(f"Goodreads widget {key}: {fresh['item_count']} valid books")
        except (OSError, ValueError, UnicodeError) as exc:
            failures.append(f"{key}: {exc}")
            if not (config.USE_CACHE_FALLBACK and config.PRESERVE_LAST_GOOD_SNAPSHOT
                    and old.get("books") and old.get("shelf") == cfg["shelf"]):
                print(f"Goodreads widget {key}: no valid fallback; leaving README unchanged: {exc}", file=sys.stderr)
                return 1
            sections[key] = {**old, "enabled": True, "title": cfg["title"], "limit": cfg["limit"],
                             "source": old.get("source", previous_meta.get("source", "unknown")),
                             "fetch_mode": "cache", "error_message": str(exc),
                             "last_successful_sync": old.get("last_successful_sync",
                                                             previous_meta.get("last_successful_sync", ""))}
            print(f"Goodreads widget {key}: cached shelf retained: {exc}")
    if not enabled:
        return use_cached_snapshot(previous_cache)
    now = utc_now_iso()
    mode = "network" if successes == enabled else "mixed" if successes else "cache"
    status = "ok" if mode == "network" else "partial_using_cache" if successes else "source_unavailable_using_cache"
    snapshot = {
        "meta": {
            "source": "goodreads_widget" if successes else previous_meta.get("source", "goodreads_widget"),
            "status": status, "fetch_mode": mode,
            "last_attempted_sync": now,
            "last_successful_sync": now if successes == enabled else previous_meta.get("last_successful_sync", ""),
            "error_message": "; ".join(failures),
        },
        "sections": sections,
    }
    if not valid_cached_snapshot(snapshot):
        print("Invalid Goodreads widget snapshot; prior README retained.", file=sys.stderr)
        return 1
    write_json(config.CACHE_PATH, snapshot, indent=config.JSON_INDENT, sort_keys=config.JSON_SORT_KEYS)
    print(f"Goodreads widget sync: {successes}/{enabled} shelves live; mode={mode}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Goodreads shelf snapshot sync")
    parser.add_argument("--csv", type=Path, help="Import a local official Goodreads export")
    args = parser.parse_args()
    ensure_dir(config.DATA_DIR)
    previous_cache = read_json(config.CACHE_PATH)
    if args.csv is not None:
        return import_csv_snapshot(args.csv, previous_cache)
    if config.GOODREADS_WIDGET_ENABLED:
        return sync_widget_snapshot(previous_cache)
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
