from datetime import datetime, timezone
from typing import Any

import GoodreadsConfig as config
from GoodreadsUtils import (
    ensure_dir,
    html_escape,
    read_json,
    read_text,
    replace_between_markers,
    sha256_json,
    truncate,
    utc_now_iso,
    write_json,
    write_text_if_changed,
)


SECTION_ORDER = [
    ("currently_reading", "VISUAL_CURRENTLY_READING_TITLE"),
    ("want_to_read", "VISUAL_WANT_TO_READ_TITLE"),
    ("recent_read", "VISUAL_RECENT_READ_TITLE"),
]


# ============================================================
# HELPERS
# ============================================================

def resolve_section_limit_from_snapshot(section: dict[str, Any], fallback_name: str) -> int:
    value = section.get("limit")
    if isinstance(value, int) and value > 0:
        return value

    if config.USE_GLOBAL_SECTION_LIMIT:
        return config.GLOBAL_SECTION_LIMIT

    if fallback_name == "currently_reading":
        return config.CURRENTLY_READING_LIMIT

    if fallback_name == "want_to_read":
        return config.WANT_TO_READ_LIMIT

    if fallback_name == "recent_read":
        return config.RECENT_READ_LIMIT

    return config.GLOBAL_SECTION_LIMIT


def build_last_update_utc(snapshot: dict[str, Any]) -> str:
    meta = snapshot.get("meta", {})

    # This is the last actual data acquisition/import, not a failed retry.
    successful = str(meta.get("last_successful_sync", "")).strip()
    return successful or "unknown"


def build_visual_footer_meta_line(snapshot: dict[str, Any]) -> str:
    meta = snapshot.get("meta", {})
    parts: list[str] = []

    if getattr(config, "SHOW_LAST_SYNC", True):
        sync = str(meta.get("last_successful_sync", "")).strip()
        if sync:
            sync_label = getattr(config, "VISUAL_FOOTER_SYNC_LABEL", "SYNC")
            parts.append(f"{sync_label}: {html_escape(sync)}")

    if getattr(config, "SHOW_LAST_UPDATE", True):
        parts.append(f"LAST UPDATE: {html_escape(build_last_update_utc(snapshot))}")

    if getattr(config, "SHOW_SOURCE", True):
        parts.append(f"SOURCE: {html_escape(str(meta.get('source', '')))}")

    return " • ".join(parts)


def build_cli_meta_line(snapshot: dict[str, Any]) -> str:
    meta = snapshot.get("meta", {})
    parts: list[str] = []

    if getattr(config, "SHOW_STATUS", True):
        parts.append(f"status={meta.get('status', '')}")

    if getattr(config, "SHOW_FETCH_MODE", True):
        parts.append(f"mode={meta.get('fetch_mode', '')}")

    if getattr(config, "SHOW_LAST_SYNC", True):
        parts.append(f"sync={meta.get('last_successful_sync', '')}")

    if getattr(config, "SHOW_LAST_UPDATE", True):
        parts.append(f"{config.CLI_LABEL_LAST_UPDATE}={build_last_update_utc(snapshot)}")

    if getattr(config, "CLI_SHOW_LAST_ATTEMPT", True):
        attempted = str(meta.get("last_attempted_sync", "")).strip()
        if attempted:
            parts.append(f"last_attempt={attempted}")

    if getattr(config, "SHOW_SOURCE", True):
        parts.append(f"source={meta.get('source', '')}")

    return " | ".join(parts)


def section_enabled(section: dict[str, Any]) -> bool:
    return bool(section.get("enabled", False))


# ============================================================
# OPTION 1: COVERS ONLY
# ============================================================

def render_option1_cover(book: dict[str, Any]) -> str:
    title = str(book.get("title", "") or "")
    author = str(book.get("author", "") or "")
    link = str(book.get("link", "") or "")
    cover = str(book.get("cover", "") or "")

    alt_parts = []
    if title:
        alt_parts.append(title)
    if author:
        alt_parts.append(author)
    alt = " — ".join(alt_parts) if alt_parts else "Book cover"

    border_style = ""
    if getattr(config, "OPTION1_ENABLE_IMAGE_BORDER", False):
        border_style = f"border:1px solid {config.OPTION1_IMAGE_BORDER_COLOR};"

    style = (
        f"display:inline-block;"
        f"width:{config.OPTION1_COVER_WIDTH}px;"
        f"height:{config.OPTION1_COVER_HEIGHT}px;"
        f"object-fit:{config.OPTION1_COVER_OBJECT_FIT};"
        f"border-radius:{config.OPTION1_IMAGE_BORDER_RADIUS_PX}px;"
        f"vertical-align:top;"
        f"margin-right:4px;"
        f"{border_style}"
    )

    if getattr(config, "OPTION1_SHOW_COVERS", True) and cover:
        image_html = (
            f'<img src="{html_escape(cover)}" '
            f'width="{config.OPTION1_COVER_WIDTH}" '
            f'height="{config.OPTION1_COVER_HEIGHT}" '
            f'alt="{html_escape(alt)}" '
            f'style="{style}" />'
        )
    else:
        image_html = (
            f'<div style="display:inline-flex;align-items:center;justify-content:center;'
            f'width:{config.OPTION1_COVER_WIDTH}px;'
            f'height:{config.OPTION1_COVER_HEIGHT}px;'
            f'background:{config.OPTION1_FALLBACK_BG};'
            f'color:{config.OPTION1_FALLBACK_TEXT_COLOR};'
            f'border-radius:{config.OPTION1_IMAGE_BORDER_RADIUS_PX}px;'
            f'font-size:9px;text-align:center;padding:4px;'
            f'vertical-align:top;margin-right:4px;{border_style}">'
            f'No cover'
            f'</div>'
        )

    if link:
        return f'<a href="{html_escape(link)}">{image_html}</a>'

    return image_html


def render_option1_section(section: dict[str, Any], section_name: str, section_title: str) -> str:
    books = section.get("books", [])

    if not section_enabled(section):
        return ""

    header = (
        f'<div align="{html_escape(config.VISUAL_SECTION_HEADER_ALIGN)}">'
        f'<sub><strong>{html_escape(section_title)}</strong></sub>'
        f'</div>'
        f'<br/>'
    )

    if not books:
        return header + f'<sub>{html_escape(config.VISUAL_EMPTY_MESSAGE)}</sub><br/>'

    covers_html = "".join(render_option1_cover(book) for book in books)
    return header + covers_html + "<br/>"


# ============================================================
# OPTION 2: CARD TABLE (OLD STYLE, OFF BY DEFAULT)
# ============================================================

def render_option2_cover(book: dict[str, Any]) -> str:
    title = str(book.get("title", "") or "")
    author = str(book.get("author", "") or "")
    link = str(book.get("link", "") or "")
    cover = str(book.get("cover", "") or "")

    alt_parts = []
    if title:
        alt_parts.append(title)
    if author:
        alt_parts.append(author)
    alt = " — ".join(alt_parts) if alt_parts else "Book cover"

    border_style = ""
    if getattr(config, "OPTION2_ENABLE_IMAGE_BORDER", False):
        border_style = f"border:1px solid {config.OPTION2_IMAGE_BORDER_COLOR};"

    style = (
        f"display:inline-block;"
        f"width:{config.OPTION2_COVER_WIDTH}px;"
        f"height:{config.OPTION2_COVER_HEIGHT}px;"
        f"object-fit:{config.OPTION2_COVER_OBJECT_FIT};"
        f"border-radius:{config.OPTION2_IMAGE_BORDER_RADIUS_PX}px;"
        f"{border_style}"
    )

    if getattr(config, "OPTION2_SHOW_COVER", True) and cover:
        image_html = (
            f'<img src="{html_escape(cover)}" '
            f'width="{config.OPTION2_COVER_WIDTH}" '
            f'height="{config.OPTION2_COVER_HEIGHT}" '
            f'alt="{html_escape(alt)}" '
            f'style="{style}" />'
        )
    else:
        image_html = (
            f'<div style="display:inline-flex;align-items:center;justify-content:center;'
            f'width:{config.OPTION2_COVER_WIDTH}px;'
            f'height:{config.OPTION2_COVER_HEIGHT}px;'
            f'background:{config.OPTION2_FALLBACK_BG};'
            f'color:{config.OPTION2_FALLBACK_TEXT_COLOR};'
            f'border-radius:{config.OPTION2_IMAGE_BORDER_RADIUS_PX}px;'
            f'font-size:9px;text-align:center;padding:4px;{border_style}">'
            f'No cover'
            f'</div>'
        )

    if getattr(config, "OPTION2_SHOW_LINK", True) and link:
        return f'<a href="{html_escape(link)}">{image_html}</a>'

    return image_html


def render_option2_cell(book: dict[str, Any]) -> str:
    cover_html = render_option2_cover(book)
    title = truncate(str(book.get("title", "") or ""), config.OPTION2_TITLE_MAX_LENGTH)
    author = truncate(str(book.get("author", "") or ""), config.OPTION2_AUTHOR_MAX_LENGTH)

    return (
        f'<td align="center" valign="top" '
        f'style="border:none !important;outline:none !important;box-shadow:none !important;'
        f'padding:{config.OPTION2_TABLE_CELL_PADDING_PX}px;'
        f'width:{config.OPTION2_TABLE_CELL_WIDTH_PX}px;'
        f'background:transparent;">'
        f'{cover_html}'
        f'<div style="margin-top:{config.OPTION2_CAPTION_TOP_MARGIN_PX}px;"><sub>{html_escape(title)}</sub></div>'
        f'<div style="margin-top:{config.OPTION2_AUTHOR_TOP_MARGIN_PX}px;"><sub>{html_escape(author)}</sub></div>'
        f'</td>'
    )


def render_option2_section(section: dict[str, Any], section_name: str, section_title: str) -> str:
    books = section.get("books", [])

    if not section_enabled(section):
        return ""

    header = (
        f'<div align="{html_escape(config.VISUAL_SECTION_HEADER_ALIGN)}">'
        f'<sub><strong>{html_escape(section_title)}</strong></sub>'
        f'</div>'
        f'<br/>'
    )

    if not books:
        return header + f'<sub>{html_escape(config.VISUAL_EMPTY_MESSAGE)}</sub><br/>'

    rows: list[str] = []
    items_per_row = max(1, config.OPTION2_ITEMS_PER_ROW)

    for start in range(0, len(books), items_per_row):
        chunk = books[start:start + items_per_row]
        row_cells = "".join(render_option2_cell(book) for book in chunk)
        rows.append(f"<tr>{row_cells}</tr>")

    table_style = (
        "border-collapse:collapse;"
        "border:none !important;"
        "outline:none !important;"
        "box-shadow:none !important;"
        "background:transparent;"
        "margin:0;"
    )

    if getattr(config, "OPTION2_FORCE_BORDERLESS_TABLE", True):
        table_style += "border-spacing:0;"

    table_html = (
        f'<table border="0" cellspacing="0" cellpadding="0" style="{table_style}">'
        f'{"".join(rows)}'
        f'</table>'
    )

    return header + table_html + "<br/>"


# ============================================================
# VISUAL FOOTER
# ============================================================

def render_visual_footer_meta(snapshot: dict[str, Any]) -> str:
    if not getattr(config, "SHOW_VISUAL_FOOTER_META", True):
        return ""

    meta_line = build_visual_footer_meta_line(snapshot)
    if not meta_line:
        return ""

    if getattr(config, "VISUAL_FOOTER_META_USE_SUB", True):
        meta_line = f"<br/><sub>{meta_line}</sub>"

    return meta_line + "<br/><br/>"


# ============================================================
# VISUAL BLOCK
# ============================================================

def render_visual_block(snapshot: dict[str, Any]) -> str:
    sections = snapshot.get("sections", {})
    lines: list[str] = []

    if getattr(config, "VISUAL_TITLE_USE_SMALL", True):
        lines.append(f'<sub><strong>{html_escape(config.VISUAL_BLOCK_TITLE)}</strong></sub>')
    else:
        lines.append(f"### {html_escape(config.VISUAL_BLOCK_TITLE)}")

    if getattr(config, "VISUAL_SHOW_DESCRIPTION", True) and str(config.VISUAL_BLOCK_DESCRIPTION).strip():
        lines.append(f'<sub>{html_escape(config.VISUAL_BLOCK_DESCRIPTION)}</sub>')

    lines.append("<br/>")

    rendered_any_section = False

    for section_id, title_attr in SECTION_ORDER:
        section = sections.get(section_id, {})
        section_title = str(getattr(config, title_attr))
        section_html = ""

        if getattr(config, "OPTION2_CARD_TABLE_ENABLED", False):
            section_html = render_option2_section(section, section_id, section_title)
        elif getattr(config, "OPTION1_COVERS_ONLY_ENABLED", True):
            section_html = render_option1_section(section, section_id, section_title)

        if section_html:
            rendered_any_section = True
            lines.append(section_html)

    if not rendered_any_section:
        lines.append(config.VISUAL_EMPTY_MESSAGE)

    footer_meta = render_visual_footer_meta(snapshot)
    if footer_meta:
        lines.append(footer_meta)

    return "\n".join(lines)


# ============================================================
# CLI BLOCK (OPTION 3)
# ============================================================

def render_cli_section(section: dict[str, Any], section_name: str, label: str) -> list[str]:
    lines: list[str] = []

    if not section_enabled(section):
        return lines

    books = section.get("books", [])
    shelf = str(section.get("shelf", ""))
    limit = resolve_section_limit_from_snapshot(section, section_name)

    if getattr(config, "CLI_SHOW_SECTION_HEADERS", True):
        header_parts = [f"[{label}]"]

        if getattr(config, "CLI_SHOW_SECTION_SHELF", True):
            header_parts.append(f"shelf={shelf}")

        if getattr(config, "CLI_SHOW_SECTION_BOOK_COUNT", True):
            header_parts.append(f"books={len(books)}")

        if getattr(config, "CLI_SHOW_SECTION_LIMIT", True):
            header_parts.append(f"limit={limit}")

        if section.get("fetch_mode") == "cache":
            header_parts.append("mode=cache")
            if section.get("last_successful_sync"):
                header_parts.append(f"sync={section['last_successful_sync']}")
        lines.append(" ".join(header_parts))

    if not books:
        lines.append("no data available")
        lines.append("")
        return lines

    for idx, book in enumerate(books, start=1):
        title = str(book.get("title", "") or "Untitled")
        author = str(book.get("author", "") or "")

        if config.CLI_MAX_TITLE_LENGTH > 0:
            title = truncate(title, config.CLI_MAX_TITLE_LENGTH)

        if config.CLI_MAX_AUTHOR_LENGTH > 0 and author:
            author = truncate(author, config.CLI_MAX_AUTHOR_LENGTH)

        line = f"{str(idx).zfill(config.CLI_BOOK_INDEX_PAD)}. {title}"
        if author:
            line += f" — {author}"

        if getattr(config, "CLI_SHOW_LINKS_INLINE", False):
            link = str(book.get("link", "") or "")
            if link:
                line += f" [{link}]"

        lines.append(line)

    lines.append("")
    return lines


def render_cli_sync_footer(snapshot: dict[str, Any]) -> str:
    """Display the last successful sync, never the last failed attempt."""
    if not getattr(config, "CLI_SHOW_LAST_SUCCESSFUL_SYNC_FOOTER", True):
        return ""

    raw = str(snapshot.get("meta", {}).get("last_successful_sync", "")).strip()
    if not raw:
        return ""
    try:
        timestamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if timestamp.tzinfo is None:
            return ""
        timestamp = timestamp.astimezone(timezone.utc)
    except ValueError:
        return ""

    months = ("January", "February", "March", "April", "May", "June",
              "July", "August", "September", "October", "November", "December")
    human_date = (
        f"{timestamp.day:02d} {months[timestamp.month - 1]} {timestamp.year}"
        f" — {timestamp:%H:%M:%S} UTC"
    )
    label = getattr(config, "CLI_LAST_SUCCESSFUL_SYNC_FOOTER_LABEL",
                    "Last successful synchronization")
    return f"<sub>{html_escape(label)}: <strong>{html_escape(human_date)}</strong></sub>"


def render_cli_block(snapshot: dict[str, Any]) -> str:
    sections = snapshot.get("sections", {})

    lines: list[str] = []
    lines.append(f"```{config.CLI_CODE_FENCE_LANGUAGE}")
    lines.append(f"# {config.CLI_BLOCK_TITLE}")

    if str(config.CLI_DESCRIPTION).strip():
        lines.append(f"# {config.CLI_DESCRIPTION}")

    meta_line = build_cli_meta_line(snapshot)
    if meta_line:
        if getattr(config, "CLI_COMPACT_META", True):
            lines.append("# " + meta_line)
        else:
            for piece in meta_line.split(" | "):
                lines.append(f"# {piece}")

    if getattr(config, "CLI_DIVIDER", True):
        lines.append("")

    for section_id, _title_attr in SECTION_ORDER:
        lines.extend(render_cli_section(sections.get(section_id, {}), section_id, section_id))

    if len(lines) <= 4:
        lines.append(config.CLI_EMPTY_MESSAGE)

    lines.append("```")

    footer = render_cli_sync_footer(snapshot)
    if footer:
        lines.extend(["", footer])

    return "\n".join(lines)


# ============================================================
# RENDER METADATA
# ============================================================

def write_render_metadata(
    snapshot: dict[str, Any],
    readme_changed: bool,
    rendered_visual: bool,
    rendered_cli: bool,
) -> None:
    payload = {
        "meta": {
            "rendered_at": utc_now_iso(),
            "render_mode": (
                f'option1={"on" if getattr(config, "OPTION1_COVERS_ONLY_ENABLED", True) else "off"}|'
                f'option2={"on" if getattr(config, "OPTION2_CARD_TABLE_ENABLED", False) else "off"}|'
                f'option3_cli={"on" if getattr(config, "OPTION3_CLI_ENABLED", True) else "off"}'
            ),
            "rendered_visual": rendered_visual,
            "rendered_cli": rendered_cli,
            "readme_changed": readme_changed,
            "snapshot_hash": sha256_json(snapshot),
        }
    }

    # Do not commit a new timestamp for an identical cached render.
    previous = read_json(config.LAST_RENDER_PATH) or {}
    old_meta = previous.get("meta", {})
    stable_keys = ("render_mode", "rendered_visual", "rendered_cli", "snapshot_hash")
    if not readme_changed and all(old_meta.get(key) == payload["meta"][key] for key in stable_keys):
        return

    write_json(
        config.LAST_RENDER_PATH,
        payload,
        indent=config.JSON_INDENT,
        sort_keys=config.JSON_SORT_KEYS,
    )


def build_empty_snapshot() -> dict[str, Any]:
    return {
        "meta": {
            "source": config.SOURCE_LABEL,
            "status": "no_snapshot",
            "fetch_mode": "none",
            "last_attempted_sync": "",
            "last_successful_sync": "",
            "error_message": "No cache file present.",
        },
        "sections": {
            "currently_reading": {
                "enabled": config.SHOW_CURRENTLY_READING_SECTION,
                "title": config.VISUAL_CURRENTLY_READING_TITLE,
                "shelf": config.CURRENTLY_READING_SHELF,
                "limit": config.CURRENTLY_READING_LIMIT,
                "item_count": 0,
                "books": [],
            },
            "want_to_read": {
                "enabled": config.SHOW_WANT_TO_READ_SECTION,
                "title": config.VISUAL_WANT_TO_READ_TITLE,
                "shelf": config.WANT_TO_READ_SHELF,
                "limit": config.WANT_TO_READ_LIMIT,
                "item_count": 0,
                "books": [],
            },
            "recent_read": {
                "enabled": config.SHOW_RECENT_READ_SECTION,
                "title": config.VISUAL_RECENT_READ_TITLE,
                "shelf": config.RECENT_READ_SHELF,
                "limit": config.RECENT_READ_LIMIT,
                "item_count": 0,
                "books": [],
            },
        },
    }


# ============================================================
# MAIN
# ============================================================

def main() -> int:
    ensure_dir(config.DATA_DIR)

    snapshot = read_json(config.CACHE_PATH)
    if snapshot is None:
        snapshot = build_empty_snapshot()

    # Reapply current display toggles and limits even in offline/cache mode.
    for section_id, enabled, limit in (
        ("currently_reading", config.SHOW_CURRENTLY_READING_SECTION, config.CURRENTLY_READING_LIMIT),
        ("want_to_read", config.SHOW_WANT_TO_READ_SECTION, config.WANT_TO_READ_LIMIT),
        ("recent_read", config.SHOW_RECENT_READ_SECTION, config.RECENT_READ_LIMIT),
    ):
        section = snapshot.get("sections", {}).get(section_id)
        if isinstance(section, dict):
            section["enabled"] = enabled
            section["limit"] = config.GLOBAL_SECTION_LIMIT if config.USE_GLOBAL_SECTION_LIMIT else limit
            section["books"] = section.get("books", [])[:max(0, section["limit"])]
            section["item_count"] = len(section["books"])

    readme = read_text(config.README_PATH)

    render_visual = getattr(config, "OPTION1_COVERS_ONLY_ENABLED", True) or getattr(config, "OPTION2_CARD_TABLE_ENABLED", False)
    render_cli = getattr(config, "OPTION3_CLI_ENABLED", True)

    if render_visual:
        visual_block = render_visual_block(snapshot)
        readme = replace_between_markers(
            readme,
            config.README_MARKER_VISUAL_START,
            config.README_MARKER_VISUAL_END,
            visual_block,
        )
    elif not getattr(config, "PRESERVE_UNUSED_BLOCKS", True):
        readme = replace_between_markers(
            readme,
            config.README_MARKER_VISUAL_START,
            config.README_MARKER_VISUAL_END,
            "",
        )

    if render_cli:
        cli_block = render_cli_block(snapshot)
        readme = replace_between_markers(
            readme,
            config.README_MARKER_CLI_START,
            config.README_MARKER_CLI_END,
            cli_block,
        )
    elif not getattr(config, "PRESERVE_UNUSED_BLOCKS", True):
        readme = replace_between_markers(
            readme,
            config.README_MARKER_CLI_START,
            config.README_MARKER_CLI_END,
            "",
        )

    changed = write_text_if_changed(config.README_PATH, readme)
    write_render_metadata(snapshot, changed, render_visual, render_cli)

    print(f"Goodreads render completed. README changed: {changed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
