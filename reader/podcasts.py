"""YouTube channels and playlists as audio podcasts.

Each is a source of kind 'youtube' whose key is YouTube's feed for a playlist (a channel is the playlist
of its uploads); each video is an item with an audio enclosure served by this app, plus an `episodes` row.
A channel's new uploads are read from that feed. The whole list of videos needs yt-dlp: it is read once
for a channel, for its back catalog, and every RELIST_HOURS for a playlist proper, whose order matters.

Audio is kept on disk only for the newest KEEP_NEWEST episodes of each channel; any other episode is
downloaded when someone first asks for its audio, and removed again after CACHE_DAYS without a listen.

Every channel also has an RSS feed of its own, at /pod/<token>/<slug>/feed.xml, for podcast apps.
"""
from __future__ import annotations

import asyncio
import html
import json
import re
import shutil
import sqlite3
import time
from email.utils import formatdate
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import httpx

from . import db, feeds
from .config import Config

KEEP_NEWEST = 3  # episodes per channel whose audio is always on disk
CACHE_DAYS = 7  # an episode downloaded on demand is removed this long after it was last requested
RELIST_HOURS = 6
PLAYLIST_URL = "https://www.youtube.com/playlist?list="
FORMAT = "139/140/bestaudio[ext=m4a]"  # 139 = ~49k HE-AAC; m4a needs no transcoding
YTDLP_TIMEOUT = 900
# YouTube refusing this exit node: "Sign in to confirm you're not a bot", or a 403 on the player API,
# which leaves only storyboard images ("Requested format is not available"). Either way, try the next node.
BLOCKED = ("confirm you", "HTTP Error 403", "Only images are available", "general SOCKS server failure")

URL_IN_TEXT = re.compile(r"https?://[^\s<>\"]+")

# yt-dlp is run one call at a time: calls share the proxy's exit-node setting.
_ytdlp_lock = asyncio.Lock()
_download_locks: dict[str, asyncio.Lock] = {}
_listed: dict[int, float] = {}  # source id: when its whole list of videos was last read


class YtdlpError(Exception):
    pass


async def _run(cmd: list[str]) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), YTDLP_TIMEOUT)
    except TimeoutError:
        proc.kill()
        raise
    assert proc.returncode is not None
    return proc.returncode, out.decode(), err.decode()


async def ytdlp(cfg: Config, args: list[str]) -> str:
    """Run yt-dlp and return its stdout. If YouTube bot-checks the exit node, try the next one."""
    base = [str(cfg.ytdlp), "--js-runtimes", "node", "--ffmpeg-location", str(cfg.ffmpeg), "--no-progress"]
    if cfg.yt_proxy:
        base += ["--proxy", cfg.yt_proxy]
    async with _ytdlp_lock:
        if not cfg.yt_exit_nodes:
            code, out, err = await _run(base + args)
            if code != 0:
                raise YtdlpError(err.strip()[-500:])
            return out
        for node in cfg.yt_exit_nodes:
            code, _, err = await _run(["tailscale", "--socket", str(cfg.ts_socket), "set", "--exit-node", node])
            if code != 0:
                raise YtdlpError(f"could not select exit node {node}: {err.strip()}")
            code, out, err = await _run(base + args)
            if code == 0:
                return out
            if not any(m in err for m in BLOCKED):
                raise YtdlpError(err.strip()[-500:])
        raise YtdlpError("YouTube bot-checked every exit node")


def slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    if not slug:
        raise ValueError(f"cannot make a slug from {title!r}")
    return slug[:40].strip("-")


def audio_path(cfg: Config, slug: str, video_id: str) -> Path:
    return cfg.pod_dir / slug / f"{video_id}.m4a"


def audio_url(cfg: Config, slug: str, video_id: str) -> str:
    return f"{cfg.base_url}/pod/{cfg.pod_token}/{slug}/{video_id}.m4a"


def feed_url(cfg: Config, slug: str) -> str:
    return f"{cfg.base_url}/pod/{cfg.pod_token}/{slug}/feed.xml"


def description_html(text: str) -> str:
    escaped = html.escape(text, quote=False)
    linked = URL_IN_TEXT.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', escaped)
    return "<p>" + linked.replace("\n", "<br>") + "</p>"


def is_uploads(channel: sqlite3.Row) -> bool:
    """Whether a channel is a YouTube channel's uploads (newest first) rather than a playlist proper (in its own order)."""
    return channel["playlist"].startswith("UU")


def add_channel(conn: sqlite3.Connection, fetched: feeds.Fetched) -> int:
    """Subscribe to the channel or playlist that a fetched YouTube feed belongs to. Episodes arrive with the next sync."""
    playlist = fetched.url.removeprefix(feeds.YOUTUBE_FEED)
    feed = fetched.parsed.feed
    # The feed of a channel's uploads is titled "Videos"; its author is the channel.
    title = feed["author"] if playlist.startswith("UU") else feed["title"]
    slug = slugify(title)
    if conn.execute("SELECT 1 FROM channels WHERE slug = ? AND playlist != ?", (slug, playlist)).fetchone():
        slug = slugify(f"{title} {playlist[-6:]}")  # another channel of the same name
    source_id = db.get_or_create_source(conn, kind="youtube", key=fetched.url, title=title)
    conn.execute("INSERT OR IGNORE INTO channels (source_id, slug, playlist) VALUES (?, ?, ?)", (source_id, slug, playlist))
    return source_id


async def video_ids(cfg: Config, http: httpx.AsyncClient, channel: sqlite3.Row, whole: bool) -> list[str]:
    """A channel's videos in YouTube's order: all of them, or only the newest few that its feed carries."""
    if whole:
        listing = json.loads(await ytdlp(cfg, [PLAYLIST_URL + channel["playlist"], "--flat-playlist", "-J"]))
        return [entry["id"] for entry in listing["entries"]]
    url = feeds.YOUTUBE_FEED + channel["playlist"]
    resp = await http.get(url)
    resp.raise_for_status()
    return [entry["yt_videoid"] for entry in feeds.parse(url, resp).parsed.entries]


def store_episode(conn: sqlite3.Connection, cfg: Config, channel: sqlite3.Row, info: dict[str, object],
                  position: int | None, read: bool) -> None:
    """Record one video (yt-dlp's full metadata) as an item and episode."""
    video_id = str(info["id"])
    timestamp = int(info["timestamp"])  # type: ignore[call-overload]
    item_id = db.add_item(
        conn, source_id=channel["source_id"], guid=f"yt:{video_id}", url=str(info["webpage_url"]),
        title=str(info["title"]), author=str(info.get("channel") or ""), published=timestamp,
        html=description_html(str(info.get("description") or "")),
        enclosure_url=audio_url(cfg, channel["slug"], video_id), read=read,
    )
    size = info.get("filesize") or info.get("filesize_approx")
    conn.execute(
        """INSERT INTO episodes (item_id, source_id, video_id, position, timestamp, duration, bytes, thumbnail)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (item_id) DO UPDATE SET position = excluded.position""",
        (item_id, channel["source_id"], video_id, position, timestamp, int(info["duration"]),  # type: ignore[call-overload]
         int(size) if size else 0, info.get("thumbnail")),  # type: ignore[call-overload]
    )


def episodes_in_order(conn: sqlite3.Connection, channel: sqlite3.Row) -> list[sqlite3.Row]:
    """A channel's episodes, newest first. A playlist's order is its own, last entry first."""
    order = "e.timestamp DESC" if is_uploads(channel) else "e.position DESC"
    return conn.execute(
        f"""SELECT e.*, i.title, i.url, i.content_html FROM episodes e JOIN items i ON i.id = e.item_id
            WHERE e.source_id = ? ORDER BY {order}""",
        (channel["source_id"],),
    ).fetchall()


def display_time(channel: sqlite3.Row, episode: sqlite3.Row, base: int) -> int:
    """When an episode is dated. Playlist entries are spaced a day apart from the first upload,
    so podcast apps list them in playlist order."""
    if is_uploads(channel):
        return episode["timestamp"]
    return base + 86400 * (episode["position"] - 1)


async def download(conn: sqlite3.Connection, cfg: Config, slug: str, video_id: str) -> Path:
    """Make sure an episode's audio is on disk and return its path."""
    path = audio_path(cfg, slug, video_id)
    lock = _download_locks.setdefault(video_id, asyncio.Lock())
    async with lock:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            await ytdlp(cfg, [f"https://www.youtube.com/watch?v={video_id}", "-f", FORMAT,
                              "-o", str(path.with_suffix(".%(ext)s"))])
            if not path.exists():
                raise YtdlpError(f"yt-dlp finished without producing {path}")
            conn.execute("UPDATE episodes SET bytes = ? WHERE video_id = ?", (path.stat().st_size, video_id))
    return path


async def sync_channel(conn: sqlite3.Connection, cfg: Config, http: httpx.AsyncClient, channel: sqlite3.Row) -> None:
    source_id, uploads = channel["source_id"], is_uploads(channel)
    known = {row["video_id"] for row in conn.execute("SELECT video_id FROM episodes WHERE source_id = ?", (source_id,))}
    newest_known: int = conn.execute("SELECT COALESCE(MAX(timestamp), 0) FROM episodes WHERE source_id = ?",
                                     (source_id,)).fetchone()[0]
    whole = not known or (not uploads and time.time() - _listed.get(source_id, 0) > RELIST_HOURS * 3600)
    if not whole and not uploads:
        return  # a playlist between listings
    ids = await video_ids(cfg, http, channel, whole)
    _listed[source_id] = time.time()
    for index, video_id in enumerate(ids, start=1):
        position = None if uploads else index
        if video_id in known:
            conn.execute("UPDATE episodes SET position = ? WHERE source_id = ? AND video_id = ?", (position, source_id, video_id))
            continue
        try:
            info = json.loads(await ytdlp(cfg, [f"https://www.youtube.com/watch?v={video_id}", "-f", FORMAT, "-j"]))
        except YtdlpError as exc:
            # One unavailable video (private, members-only, a premiere to come) must not stop the channel; it is retried.
            print(f"podcasts: skipping {video_id} in {channel['slug']}: {exc}", flush=True)
            continue
        if info.get("timestamp") is None or info.get("duration") is None:
            print(f"podcasts: skipping {video_id} in {channel['slug']}: no upload time or length yet", flush=True)
            continue
        # On a channel's first sync only the newest few arrive unread, as with feeds. Later, a channel's
        # video older than one already held is back catalog (found late, or newly public) and arrives read.
        read = index > KEEP_NEWEST if not known else uploads and info["timestamp"] <= newest_known
        store_episode(conn, cfg, channel, info, position, read=read)

    episodes = episodes_in_order(conn, channel)
    if not uploads and episodes:
        base = min(e["timestamp"] for e in episodes)
        for e in episodes:
            conn.execute("UPDATE items SET published = ? WHERE id = ?", (display_time(channel, e, base), e["item_id"]))
    for episode in episodes[:KEEP_NEWEST]:
        await download(conn, cfg, channel["slug"], episode["video_id"])
    prune(cfg, channel, episodes)
    write_static_feed(conn, cfg, channel)


def prune(cfg: Config, channel: sqlite3.Row, episodes: list[sqlite3.Row]) -> None:
    """Remove audio outside the newest KEEP_NEWEST that nobody has asked for in CACHE_DAYS."""
    cutoff = time.time() - CACHE_DAYS * 86400
    for episode in episodes[KEEP_NEWEST:]:
        path = audio_path(cfg, channel["slug"], episode["video_id"])
        if path.exists() and (episode["last_access"] or 0) < cutoff and path.stat().st_mtime < cutoff:
            path.unlink()


async def sync_all(conn: sqlite3.Connection, cfg: Config) -> None:
    channels = conn.execute("SELECT * FROM channels").fetchall()
    async with feeds.client() as http:
        for channel in channels:
            error = None
            try:
                await sync_channel(conn, cfg, http, channel)
            except (YtdlpError, TimeoutError, httpx.HTTPError, feeds.NotAFeed) as exc:
                # A failing channel must not stop the others; the error is shown on the Sources page.
                error = f"{type(exc).__name__}: {exc}"
            conn.execute("UPDATE sources SET last_checked = ?, last_error = ? WHERE id = ?",
                         (int(time.time()), error, channel["source_id"]))
    # Audio of channels that no longer exist.
    slugs = {channel["slug"] for channel in channels}
    if cfg.pod_dir.exists():
        for directory in cfg.pod_dir.iterdir():
            if directory.is_dir() and directory.name not in slugs:
                shutil.rmtree(directory)


def feed_xml(conn: sqlite3.Connection, cfg: Config, channel: sqlite3.Row) -> str:
    source = conn.execute("SELECT title FROM sources WHERE id = ?", (channel["source_id"],)).fetchone()
    episodes = episodes_in_order(conn, channel)
    base = min((e["timestamp"] for e in episodes), default=0)
    items = []
    for e in episodes:
        path = audio_path(cfg, channel["slug"], e["video_id"])
        items.append(f"""  <item>
    <title>{escape(e["title"])}</title>
    <guid isPermaLink="false">yt:{e["video_id"]}</guid>
    <link>{escape(e["url"])}</link>
    <pubDate>{formatdate(display_time(channel, e, base), usegmt=True)}</pubDate>
    <description>{escape(e["content_html"])}</description>
    <itunes:duration>{e["duration"]}</itunes:duration>
    <itunes:image href={quoteattr(e["thumbnail"] or "")}/>
    <enclosure url={quoteattr(audio_url(cfg, channel["slug"], e["video_id"]))} length="{path.stat().st_size if path.exists() else e["bytes"]}" type="audio/mp4"/>
  </item>""")
    image = episodes[0]["thumbnail"] or "" if episodes else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
<channel>
  <title>{escape(source["title"])}</title>
  <link>{escape(PLAYLIST_URL + channel["playlist"])}</link>
  <description>Audio from YouTube, mirrored for personal listening.</description>
  <language>en</language>
  <itunes:image href={quoteattr(image)}/>
{chr(10).join(items)}
</channel>
</rss>
"""


def write_static_feed(conn: sqlite3.Connection, cfg: Config, channel: sqlite3.Row) -> None:
    """Also publish the feed as a file under pod_feed_dir, where the pre-reader feed URLs are served from."""
    directory = cfg.pod_feed_dir / channel["slug"]
    directory.mkdir(parents=True, exist_ok=True)
    partial = directory / "feed.xml.partial"
    partial.write_text(feed_xml(conn, cfg, channel))
    partial.replace(directory / "feed.xml")
