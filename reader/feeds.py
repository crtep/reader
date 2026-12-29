"""RSS and Atom feeds: finding the feed behind a pasted address, and polling."""
from __future__ import annotations

import asyncio
import calendar
import re
import sqlite3
import time
import traceback
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlsplit

import feedparser
import httpx

from . import content, db

USER_AGENT = "reader/0.1 (personal feed reader)"
# A feed seen for the first time only puts this many of its newest entries in the feed as unread;
# older ones are stored as already read so that importing 100 feeds doesn't bury everything.
NEW_FEED_UNREAD_ITEMS = 2
CONCURRENCY = 6

ALTERNATE_LINK = re.compile(r"""<link[^>]+type=["']application/(?:rss|atom)\+xml["'][^>]*>""", re.IGNORECASE)
HREF = re.compile(r"""href=["']([^"']+)["']""", re.IGNORECASE)
# YouTube has a feed for every playlist. A channel's long videos (no Shorts) are the playlist named
# after it: channel UCxyz, playlist UULFxyz. Sources with these feeds are podcasts (see podcasts.py).
YOUTUBE_FEED = "https://www.youtube.com/feeds/videos.xml?playlist_id="
YOUTUBE_CHANNEL = re.compile(r'(?:channel_id=|"channelId":")UC([\w-]{22})')


class NotAFeed(Exception):
    pass


@dataclass(frozen=True)
class Fetched:
    url: str
    parsed: feedparser.FeedParserDict
    etag: str | None
    last_modified: str | None


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=30)


def parse(url: str, resp: httpx.Response) -> Fetched:
    # feedparser's own sanitizer is off: it strips the attributes that tweets are read from, and
    # content.sanitize cleans every post before it is stored.
    parsed = feedparser.parse(resp.content, sanitize_html=False)
    if not parsed.version:
        raise NotAFeed(url)
    return Fetched(url, parsed, resp.headers.get("etag"), resp.headers.get("last-modified"))


def feed_of_page(url: str, page: str) -> str | None:
    """The feed a web page stands for: the one it declares, or on YouTube the feed of a playlist page,
    or of the channel that a channel or video page belongs to."""
    parts = urlsplit(url)
    if (parts.hostname or "").endswith("youtube.com"):
        if parts.path == "/playlist":
            return YOUTUBE_FEED + parse_qs(parts.query)["list"][0]
        channel = YOUTUBE_CHANNEL.search(page)
        return YOUTUBE_FEED + "UULF" + channel.group(1) if channel else None
    tag = ALTERNATE_LINK.search(page)
    href = HREF.search(tag.group(0)) if tag else None
    return urljoin(url, href.group(1)) if href else None


async def discover(http: httpx.AsyncClient, url: str) -> Fetched:
    """Fetch the feed at `url`, or the feed of the page at `url`."""
    resp = await http.get(url)
    resp.raise_for_status()
    if "html" in resp.headers.get("content-type", ""):
        feed_url = feed_of_page(str(resp.url), resp.text)
        if feed_url is None:
            raise NotAFeed(url)
        resp = await http.get(feed_url)
        resp.raise_for_status()
        return parse(feed_url, resp)
    return parse(url, resp)


def substack_host(url: str) -> str | None:
    """'x.substack.com' if `url` is on a Substack subdomain, else None."""
    host = (urlsplit(url).hostname or "").lower()
    return host if host.endswith(".substack.com") else None


def store_entries(conn: sqlite3.Connection, source_id: int, parsed: feedparser.FeedParserDict) -> None:
    substack = conn.execute("SELECT substack FROM sources WHERE id = ?", (source_id,)).fetchone()["substack"]
    first_fetch = conn.execute("SELECT 1 FROM items WHERE source_id = ? LIMIT 1", (source_id,)).fetchone() is None
    now = int(time.time())
    entries: list[tuple[int, feedparser.FeedParserDict]] = []
    for entry in parsed.entries:
        stamp = entry.get("published_parsed") or entry.get("updated_parsed")
        entries.append((calendar.timegm(stamp) if stamp else now, entry))
    entries.sort(key=lambda pair: pair[0], reverse=True)

    for rank, (published, entry) in enumerate(entries):
        link = entry.get("link")
        guid = entry.get("id") or link or entry.get("title")
        if not guid:
            raise ValueError(f"feed entry in source {source_id} has no id, link or title")
        body = entry.get("content")
        html = body[0]["value"] if body else entry.get("summary", "")
        title = entry.get("title") or "(untitled)"
        audio = [e for e in entry.get("enclosures", []) if e.get("type", "").startswith("audio/")]
        db.add_item(
            conn,
            source_id=source_id,
            guid=guid,
            url=link,
            title=title,
            author=entry.get("author", ""),
            published=published,
            html=html,
            enclosure_url=audio[0]["href"] if audio else None,
            read=first_fetch and rank >= NEW_FEED_UNREAD_ITEMS,
            paywalled=substack is not None and content.is_paywalled(html),
            # A summary alongside the full text may be the post's subtitle; a summary that is the text is not.
            subtitle=content.subtitle_of(entry.get("summary", ""), html, title, substack=substack is not None) if body else "",
        )


def subscribe(conn: sqlite3.Connection, fetched: Fetched) -> int:
    """Subscribe to a fetched feed and store what it holds. Returns the source id."""
    source_id = db.get_or_create_source(
        conn, kind="feed", key=fetched.url, title=fetched.parsed.feed.get("title") or fetched.url,
        substack=substack_host(fetched.url),
    )
    store_entries(conn, source_id, fetched.parsed)
    conn.execute("UPDATE sources SET etag = ?, last_modified = ?, last_checked = ?, last_error = NULL WHERE id = ?",
                 (fetched.etag, fetched.last_modified, int(time.time()), source_id))
    return source_id


async def poll_one(conn: sqlite3.Connection, http: httpx.AsyncClient, source: sqlite3.Row) -> None:
    headers: dict[str, str] = {}
    if source["etag"]:
        headers["If-None-Match"] = source["etag"]
    if source["last_modified"]:
        headers["If-Modified-Since"] = source["last_modified"]
    error = None
    try:
        resp = await http.get(source["key"], headers=headers)
        if resp.status_code != 304:
            resp.raise_for_status()
            fetched = parse(source["key"], resp)
            store_entries(conn, source["id"], fetched.parsed)
            conn.execute("UPDATE sources SET etag = ?, last_modified = ? WHERE id = ?",
                         (fetched.etag, fetched.last_modified, source["id"]))
    except Exception as exc:
        # A failing feed must not stop the others; the error is shown on the Sources page.
        if not isinstance(exc, (httpx.HTTPError, NotAFeed)):
            traceback.print_exc()
        error = f"{type(exc).__name__}: {exc}"
    conn.execute("UPDATE sources SET last_checked = ?, last_error = ? WHERE id = ?", (int(time.time()), error, source["id"]))


async def poll_all(conn: sqlite3.Connection) -> None:
    sources = conn.execute("SELECT * FROM sources WHERE kind = 'feed' ORDER BY last_checked").fetchall()
    gate = asyncio.Semaphore(CONCURRENCY)
    async with client() as http:
        async def run(source: sqlite3.Row) -> None:
            async with gate:
                await poll_one(conn, http, source)
        await asyncio.gather(*(run(s) for s in sources))


def import_opml(conn: sqlite3.Connection, data: bytes) -> int:
    """Register every feed of an OPML document without fetching it; the next poll fills them in. Returns how many were new."""
    before = conn.total_changes
    for node in ET.fromstring(data).iter("outline"):
        if "xmlUrl" in node.attrib:
            url = node.attrib["xmlUrl"]
            conn.execute("INSERT OR IGNORE INTO sources (kind, key, title, substack) VALUES ('feed', ?, ?, ?)",
                         (url, node.attrib.get("title") or node.attrib.get("text") or url, substack_host(url)))
    return conn.total_changes - before
