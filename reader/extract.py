"""Save-a-link: fetch a page and keep its readable article content."""
from __future__ import annotations

import sqlite3
import time

import httpx
import trafilatura

from . import content, db

BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"


class NoArticle(Exception):
    pass


async def save_url(conn: sqlite3.Connection, url: str) -> int:
    """Store the article at `url` as a saved link. Returns the item id."""
    async with httpx.AsyncClient(headers={"User-Agent": BROWSER_UA}, follow_redirects=True, timeout=30) as http:
        resp = await http.get(url)
        resp.raise_for_status()
    page = resp.text
    html = trafilatura.extract(page, output_format="html", include_images=True, include_links=True, url=url)
    if html is None:
        raise NoArticle(url)
    meta = trafilatura.extract_metadata(page, default_url=url)
    source_id = db.get_or_create_source(conn, kind="saved", key="saved", title="Saved links")
    title = meta.title if meta and meta.title else url
    return db.add_item(
        conn, source_id=source_id, guid=url, url=url, title=title,
        author=(meta.author or meta.sitename or "") if meta else "",
        published=int(time.time()), html=html,
        subtitle=content.subtitle_of(meta.description or "", html, title) if meta else "",
    )
