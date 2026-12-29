"""SQLite storage. One connection per task; WAL so the web and SMTP processes can share the file."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from . import content

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                -- 'feed', 'youtube' (a feed whose videos are kept as audio), 'email' or 'saved'
    key TEXT NOT NULL UNIQUE,          -- feed, youtube: the feed's URL; email: 'mail:' + List-Id or sender; saved: 'saved'
    title TEXT NOT NULL,
    etag TEXT,
    last_modified TEXT,
    last_checked INTEGER,
    last_error TEXT,
    substack TEXT,                     -- publication host (x.substack.com) for Substack sources, else NULL
    approved INTEGER NOT NULL DEFAULT 1, -- 0: an email sender not yet approved; its mail shows under Other mail
    muted INTEGER NOT NULL DEFAULT 0   -- 1: an unsubscribed email sender; its mail is discarded
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    guid TEXT NOT NULL,
    url TEXT,
    title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    published INTEGER NOT NULL,        -- unix seconds
    added INTEGER NOT NULL,
    content_html TEXT NOT NULL,        -- sanitized
    excerpt TEXT NOT NULL DEFAULT '',
    subtitle TEXT NOT NULL DEFAULT '', -- plain text: the post's dek (a Substack subtitle), or ''
    enclosure_url TEXT,                -- audio, played on the article page
    starred INTEGER NOT NULL DEFAULT 0,
    read_at INTEGER,                   -- NULL: unread
    paywalled INTEGER NOT NULL DEFAULT 0,  -- Substack feed post cut off for non-paying readers
    raw_html TEXT,                     -- emails only: the original HTML, shown in a sandboxed frame
    UNIQUE (source_id, guid)
);
CREATE INDEX IF NOT EXISTS items_source ON items (source_id, published DESC);
CREATE INDEX IF NOT EXISTS items_read_published ON items (read_at, published DESC);
-- Podcasts (see podcasts.py): a YouTube playlist per 'youtube' source, an episode per item.
CREATE TABLE IF NOT EXISTS channels (
    source_id INTEGER PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
    slug TEXT NOT NULL UNIQUE,         -- directory and URL name
    playlist TEXT NOT NULL UNIQUE      -- YouTube playlist id: a channel's uploads (UULF...) or a playlist proper
);
CREATE TABLE IF NOT EXISTS episodes (
    item_id INTEGER PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    video_id TEXT NOT NULL,
    position INTEGER,                  -- place in the playlist, for playlists proper
    timestamp INTEGER NOT NULL,        -- upload time
    duration INTEGER NOT NULL,         -- seconds
    bytes INTEGER NOT NULL,            -- audio size: yt-dlp's estimate until downloaded, then exact
    thumbnail TEXT,
    last_access INTEGER,               -- when the audio was last requested
    UNIQUE (source_id, video_id)
);
"""


def connect(path: Path) -> sqlite3.Connection:
    # Autocommit: every statement is its own transaction. Several tasks and two processes write to this
    # file, and an implicit transaction left open across an `await` would hold the write lock for as
    # long as a download takes and make the other writers fail with "database is locked".
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


def get_or_create_source(
    conn: sqlite3.Connection, *, kind: str, key: str, title: str, substack: str | None = None, approved: bool = True,
) -> int:
    row = conn.execute("SELECT id FROM sources WHERE key = ?", (key,)).fetchone()
    if row is not None:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO sources (kind, key, title, substack, approved) VALUES (?, ?, ?, ?, ?)",
        (kind, key, title, substack, int(approved)),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def add_item(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    guid: str,
    url: str | None,
    title: str,
    author: str,
    published: int,
    html: str,
    enclosure_url: str | None = None,
    read: bool = False,
    paywalled: bool = False,
    raw_html: str | None = None,
    subtitle: str = "",
) -> int:
    """Insert an item, or refresh the text of one already stored (posts get edited). Returns its id."""
    clean = content.sanitize(html)
    now = int(time.time())
    row = conn.execute(
        """INSERT INTO items
           (source_id, guid, url, title, author, published, added, content_html, excerpt,
            enclosure_url, read_at, paywalled, raw_html, subtitle)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (source_id, guid) DO UPDATE SET
               title = excluded.title, author = excluded.author, url = excluded.url,
               content_html = excluded.content_html, excerpt = excluded.excerpt, subtitle = excluded.subtitle,
               paywalled = excluded.paywalled, raw_html = excluded.raw_html, enclosure_url = excluded.enclosure_url
           RETURNING id""",
        (source_id, guid, url, title, author, published, now, clean, content.excerpt_of(clean),
         enclosure_url, now if read else None, int(paywalled), raw_html, subtitle),
    ).fetchone()
    return int(row["id"])
