"""Web UI."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import os
import sqlite3
import time
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from . import config, content, db, extract, feeds, mail, podcasts

HERE = Path(__file__).parent
PAGE_SIZE = 50
templates = Jinja2Templates(directory=HERE / "templates")


def ago(ts: int) -> str:
    delta = int(time.time()) - ts
    if delta < 3600:
        return f"{max(delta // 60, 1)}m"
    if delta < 86400:
        return f"{delta // 3600}h"
    if delta < 86400 * 7:
        return f"{delta // 86400}d"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%b %-d, %Y")


templates.env.filters["ago"] = ago
templates.env.filters["dateline"] = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%B %-d, %Y")
templates.env.filters["isodate"] = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()


# Appended to static file URLs so browsers fetch the new CSS and JS after every deploy.
templates.env.globals["static_version"] = str(int(max(f.stat().st_mtime for f in (HERE / "static").iterdir())))


def hash_password(password: str, salt: bytes) -> str:
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def password_ok(password: str, stored: str) -> bool:
    _, salt_hex, _ = stored.split("$")
    return hmac.compare_digest(hash_password(password, bytes.fromhex(salt_hex)), stored)


def conn_of(request: Request) -> sqlite3.Connection:
    return request.app.state.conn


def page(request: Request, name: str, status_code: int = 200, **context: object) -> Response:
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def authed(request: Request) -> bool:
    return request.session.get("user") == "owner"


def login_redirect(request: Request) -> RedirectResponse:
    return RedirectResponse("/login?" + urlencode({"next": str(request.url.path) + ("?" + request.url.query if request.url.query else "")}), 303)


async def login(request: Request) -> Response:
    cfg: config.Config = request.app.state.cfg
    if request.method == "POST":
        form = await request.form()
        password = form["password"]
        assert isinstance(password, str)
        await asyncio.sleep(1)  # slows down guessing
        if password_ok(password, cfg.password_hash):
            request.session["user"] = "owner"
            target = request.query_params.get("next", "/")
            return RedirectResponse(target if target.startswith("/") and not target.startswith("//") else "/", 303)
        return page(request, "login.html", status_code=401, error="Wrong password.")
    return page(request, "login.html", error=None)


async def logout(request: Request) -> Response:
    request.session.clear()
    return RedirectResponse("/login", 303)


# Named views of the item list (i = items, s = sources). The feed keeps posts once read (the list marks them);
# the paywalled and other-mail views are queues of unread items.
VIEWS: dict[str, tuple[str, str]] = {
    "feed": ("Feed", "i.paywalled = 0 AND s.approved = 1"),
    "paywalled": ("Paywalled", "i.read_at IS NULL AND i.paywalled = 1 AND s.approved = 1"),
    "other": ("Other mail", "i.read_at IS NULL AND s.approved = 0"),
    "starred": ("Starred", "i.starred = 1"),
    "saved": ("Saved links", "s.kind = 'saved'"),
    "read": ("Read", "i.read_at IS NOT NULL"),
    "all": ("Everything", "1"),
}


async def index(request: Request) -> Response:
    if not authed(request):
        return login_redirect(request)
    conn = conn_of(request)
    q = request.query_params
    view = q.get("view", "feed")
    heading, condition = VIEWS[view]
    where = [condition]
    args: list[object] = []
    if q.get("q"):
        # Search looks at everything, read or not, whatever view it was started from.
        heading = f"Search: {q['q']}"
        where = ["(i.title LIKE ? OR i.subtitle LIKE ? OR i.author LIKE ? OR i.excerpt LIKE ? OR s.title LIKE ?)"]
        args = [f"%{q['q']}%"] * 5
    elif "source" in q:
        where.append("i.source_id = ?")
        args.append(int(q["source"]))
        heading = conn.execute("SELECT title FROM sources WHERE id = ?", (int(q["source"]),)).fetchone()["title"]
    offset = int(q.get("offset", "0"))
    rows = conn.execute(
        f"""SELECT i.id, i.title, i.subtitle, i.author, i.published, i.excerpt, i.starred, i.read_at,
                   i.enclosure_url, s.title AS source_title, s.id AS source_id, s.kind
            FROM items i JOIN sources s ON s.id = i.source_id
            WHERE {" AND ".join(where)}
            ORDER BY {"i.read_at" if view == "read" and not q.get("q") else "i.published"} DESC LIMIT ? OFFSET ?""",
        (*args, PAGE_SIZE + 1, offset),
    ).fetchall()
    params = {k: v for k, v in q.items() if k != "offset"}
    more = "/?" + urlencode({**params, "offset": offset + PAGE_SIZE}) if len(rows) > PAGE_SIZE else None
    by_day = view != "read" or bool(q.get("q"))  # rows in publication order can be grouped under day headings
    # The feed itself has no heading: it is the front page.
    return page(request, "list.html", items=rows[:PAGE_SIZE], heading=heading if params else None, more=more, by_day=by_day)


async def item(request: Request) -> Response:
    if not authed(request):
        return login_redirect(request)
    conn = conn_of(request)
    item_id = int(request.path_params["id"])
    conn.execute("UPDATE items SET read_at = ? WHERE id = ? AND read_at IS NULL", (int(time.time()), item_id))
    row = conn.execute(
        """SELECT i.*, s.title AS source_title, s.approved FROM items i JOIN sources s ON s.id = i.source_id
           WHERE i.id = ?""",
        (item_id,),
    ).fetchone()
    if row is None:
        return Response("No such item", 404)
    # Unapproved senders' mail is shown as sent; for other emails ?original=1 asks for the same.
    original = row["raw_html"] is not None and (not row["approved"] or "original" in request.query_params)
    # Audio items carry show notes, not an article, so they get no word count.
    words = None if row["enclosure_url"] else content.word_count(row["content_html"])
    return page(request, "item.html", item=row, original=original, words=words)


ACTIONS: dict[str, str] = {
    "star": "starred = 1",
    "unstar": "starred = 0",
    "unread": "read_at = NULL",
}


async def item_action(request: Request) -> Response:
    if not authed(request):
        return Response("Not logged in", 401)
    conn = conn_of(request)
    form = await request.form()
    action = form["action"]
    assert isinstance(action, str)
    item_id = int(request.path_params["id"])
    if action == "delete":
        # Deleting one item is offered for emails only: a feed post would come back at the next poll.
        deleted = conn.execute(
            "DELETE FROM items WHERE id = ? AND source_id IN (SELECT id FROM sources WHERE kind = 'email')", (item_id,)
        ).rowcount
        return Response(status_code=204) if deleted else Response("Not an email", 400)
    conn.execute(f"UPDATE items SET {ACTIONS[action]} WHERE id = ?", (item_id,))
    # Going back to the article would mark it read again, so "mark unread" returns to the feed.
    return RedirectResponse("/" if action == "unread" else f"/item/{item_id}", 303)


# The Sources page lists sources by how they arrive. A YouTube channel arrives as a feed.
FORMATS: dict[str, str] = {"feed": "RSS", "youtube": "RSS", "email": "Email"}


async def sources_page(request: Request) -> Response:
    if not authed(request):
        return login_redirect(request)
    conn = conn_of(request)
    cfg: config.Config = request.app.state.cfg
    rows = conn.execute(
        """SELECT s.*, c.slug,
                  (SELECT COUNT(*) FROM items i WHERE i.source_id = s.id) AS total,
                  (SELECT COUNT(*) FROM items i WHERE i.source_id = s.id AND i.read_at IS NULL AND i.paywalled = 0) AS unread
           FROM sources s LEFT JOIN channels c ON c.source_id = s.id
           WHERE s.kind != 'saved' ORDER BY s.title COLLATE NOCASE"""
    ).fetchall()
    formats: dict[str, list[sqlite3.Row]] = {"RSS": [], "Email": []}
    for row in rows:
        formats[FORMATS[row["kind"]]].append(row)
    # How many unread items each view of the list holds.
    unread = dict(conn.execute(
        """SELECT CASE WHEN s.approved = 0 THEN 'other' WHEN i.paywalled THEN 'paywalled' ELSE 'feed' END, COUNT(*)
           FROM items i JOIN sources s ON s.id = i.source_id WHERE i.read_at IS NULL GROUP BY 1"""
    ).fetchall())
    return page(request, "sources.html", formats=formats, views=VIEWS, unread=unread,
                message=request.query_params.get("message"), mail_address=cfg.mail_address,
                pod_base=f"{cfg.base_url}/pod/{cfg.pod_token}")


def sources_redirect(message: str) -> RedirectResponse:
    return RedirectResponse("/sources?" + urlencode({"message": message}), 303)


async def source_add(request: Request) -> Response:
    """Subscribe to the feed at, or behind, a pasted address. A YouTube channel, video or playlist becomes a podcast."""
    if not authed(request):
        return Response("Not logged in", 401)
    form = await request.form()
    url = str(form["url"]).strip()
    try:
        async with feeds.client() as http:
            fetched = await feeds.discover(http, url)
    except feeds.NotAFeed:
        return sources_redirect(f"No feed found at {url}")
    except httpx.HTTPError as exc:
        return sources_redirect(f"Could not fetch {url}: {exc}")
    if fetched.url.startswith(feeds.YOUTUBE_FEED):
        source_id = podcasts.add_channel(conn_of(request), fetched)
        request.app.state.pod_now.set()
    else:
        source_id = feeds.subscribe(conn_of(request), fetched)
    title = conn_of(request).execute("SELECT title FROM sources WHERE id = ?", (source_id,)).fetchone()["title"]
    return sources_redirect(f"Subscribed to {title}")


def pod_channel(request: Request) -> sqlite3.Row | None:
    """The channel a /pod/<token>/<slug>/... URL names, or None if the token or slug is wrong."""
    cfg: config.Config = request.app.state.cfg
    if not hmac.compare_digest(request.path_params["token"], cfg.pod_token):
        return None
    return conn_of(request).execute("SELECT * FROM channels WHERE slug = ?", (request.path_params["slug"],)).fetchone()


async def pod_feed(request: Request) -> Response:
    """A channel's podcast RSS. No login: podcast apps can't log in, so the token in the URL is the key."""
    channel = pod_channel(request)
    if channel is None:
        return Response("Not found", 404)
    return Response(podcasts.feed_xml(conn_of(request), request.app.state.cfg, channel), media_type="application/rss+xml")


async def pod_audio(request: Request) -> Response:
    """An episode's audio. If it isn't on disk it is downloaded first, which can take a minute."""
    conn = conn_of(request)
    cfg: config.Config = request.app.state.cfg
    channel = pod_channel(request)
    if channel is None:
        return Response("Not found", 404)
    video_id = request.path_params["video_id"]
    episode = conn.execute("SELECT * FROM episodes WHERE source_id = ? AND video_id = ?",
                           (channel["source_id"], video_id)).fetchone()
    if episode is None:
        return Response("Not found", 404)
    path = podcasts.audio_path(cfg, channel["slug"], video_id)
    if request.method == "HEAD" and not path.exists():
        return Response(media_type="audio/mp4")  # a probe must not trigger a download
    try:
        path = await podcasts.download(conn, cfg, channel["slug"], video_id)
    except (podcasts.YtdlpError, TimeoutError) as exc:
        return Response(f"Could not fetch this episode from YouTube: {exc}", 502)
    conn.execute("UPDATE episodes SET last_access = ? WHERE item_id = ?", (int(time.time()), episode["item_id"]))
    return FileResponse(path, media_type="audio/mp4")


async def source_import(request: Request) -> Response:
    if not authed(request):
        return Response("Not logged in", 401)
    upload = (await request.form())["opml"]
    assert isinstance(upload, UploadFile)
    added = feeds.import_opml(conn_of(request), await upload.read())
    request.app.state.poll_now.set()
    return sources_redirect(f"Imported {added} new feeds")


def unsubscribe(conn: sqlite3.Connection, source_id: int) -> None:
    # A feed is simply dropped. An email sender keeps sending, so it is kept as a muted source whose mail
    # is discarded, and can be resubscribed. A Substack publication is treated as an email sender even
    # when it came by RSS: dropping it would let its next email subscribe to it again.
    row = conn.execute("SELECT kind, substack FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row["kind"] == "email" or row["substack"]:
        conn.execute("DELETE FROM items WHERE source_id = ?", (source_id,))
        conn.execute("UPDATE sources SET kind = 'email', muted = 1 WHERE id = ?", (source_id,))
    else:
        conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))


# What each action on a source sets. A Substack comes one way only: by email for a paid subscription (its
# emails are kept, its feed is not polled), by feed for a free one (its feed is polled, its emails are discarded).
SOURCE_ACTIONS: dict[str, str] = {
    "resubscribe": "muted = 0",
    "approve": "approved = 1",
    "by-email": "kind = 'email'",
    "by-feed": "kind = 'feed', etag = NULL, last_modified = NULL",
}


async def source_action(request: Request) -> Response:
    """Rename, unsubscribe, or one of SOURCE_ACTIONS. Goes back to `next` (a path here), else to the Sources page."""
    if not authed(request):
        return Response("Not logged in", 401)
    conn = conn_of(request)
    form = await request.form()
    source_id, action = int(request.path_params["id"]), str(form["action"])
    if action == "rename":
        conn.execute("UPDATE sources SET title = ? WHERE id = ?", (str(form["title"]).strip(), source_id))
    elif action == "unsubscribe":
        unsubscribe(conn, source_id)
    else:
        conn.execute(f"UPDATE sources SET {SOURCE_ACTIONS[action]} WHERE id = ?", (source_id,))
        request.app.state.poll_now.set()  # a Substack switched to its feed is read at once
    target = form.get("next")
    if isinstance(target, str) and target.startswith("/") and not target.startswith("//"):
        return RedirectResponse(target, 303)
    return RedirectResponse("/sources", 303)


async def refresh(request: Request) -> Response:
    if not authed(request):
        return Response("Not logged in", 401)
    request.app.state.poll_now.set()
    request.app.state.pod_now.set()
    return sources_redirect("Refreshing")


async def save(request: Request) -> Response:
    """GET shows a confirm page (for the bookmarklet); POST saves the link."""
    if not authed(request):
        return login_redirect(request)
    if request.method == "GET":
        return page(request, "save.html", url=request.query_params.get("url", ""), error=None)
    form = await request.form()
    url = str(form["url"]).strip()
    try:
        item_id = await extract.save_url(conn_of(request), url)
    except extract.NoArticle:
        return page(request, "save.html", url=url, error="Couldn't find an article on that page.")
    except httpx.HTTPError as exc:
        return page(request, "save.html", url=url, error=f"Couldn't fetch that page: {exc}")
    return RedirectResponse(f"/item/{item_id}", 303)


async def every(minutes: float, wake: asyncio.Event, work: Callable[[], Awaitable[object]]) -> None:
    """Do `work` now, then again every `minutes`, or sooner whenever `wake` is set."""
    while True:
        wake.clear()
        await work()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), timeout=minutes * 60)


async def mail_ingester(app: Starlette) -> None:
    """Files messages the SMTP receiver has spooled."""
    cfg: config.Config = app.state.cfg
    conn = db.connect(cfg.db_path)
    while True:
        mail.ingest_spool(conn, cfg)
        await asyncio.sleep(5)


def task_stopped(task: asyncio.Task[None]) -> None:
    """A dead background task would leave the UI up with stale content, so take the process down (systemd restarts it)."""
    if not task.cancelled() and task.exception() is not None:
        traceback.print_exception(task.exception())
        os._exit(1)


@contextlib.asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[None]:
    cfg: config.Config = app.state.cfg
    app.state.conn = db.connect(cfg.db_path)
    app.state.poll_now, app.state.pod_now = asyncio.Event(), asyncio.Event()
    # Each background task has a database connection of its own.
    feeds_conn, pod_conn = db.connect(cfg.db_path), db.connect(cfg.db_path)
    tasks = [
        asyncio.create_task(every(cfg.poll_minutes, app.state.poll_now, lambda: feeds.poll_all(feeds_conn))),
        asyncio.create_task(every(cfg.poll_minutes, app.state.pod_now, lambda: podcasts.sync_all(pod_conn, cfg))),
        asyncio.create_task(mail_ingester(app)),
    ]
    for task in tasks:
        task.add_done_callback(task_stopped)
    yield
    for task in tasks:
        task.cancel()


def create_app() -> Starlette:
    cfg = config.load()
    app = Starlette(
        routes=[
            Route("/", index),
            Route("/login", login, methods=["GET", "POST"]),
            Route("/logout", logout, methods=["POST"]),
            Route("/item/{id:int}", item),
            Route("/item/{id:int}/action", item_action, methods=["POST"]),
            Route("/sources", sources_page),
            Route("/sources/add", source_add, methods=["POST"]),
            Route("/sources/import", source_import, methods=["POST"]),
            Route("/pod/{token}/{slug}/feed.xml", pod_feed),
            Route("/pod/{token}/{slug}/{video_id}.m4a", pod_audio),
            Route("/sources/refresh", refresh, methods=["POST"]),
            Route("/sources/{id:int}", source_action, methods=["POST"]),
            Route("/save", save, methods=["GET", "POST"]),
            Mount("/static", StaticFiles(directory=HERE / "static"), name="static"),
        ],
        middleware=[
            Middleware(SessionMiddleware, secret_key=cfg.secret, max_age=60 * 60 * 24 * 90,
                       same_site="lax", https_only=cfg.base_url.startswith("https://")),
        ],
        lifespan=lifespan,
    )
    app.state.cfg = cfg
    templates.env.globals["base_url"] = cfg.base_url
    return app
