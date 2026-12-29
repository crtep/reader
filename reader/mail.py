"""Newsletters by email: a small SMTP receiver that turns each message into an item.

Mail must be addressed to <token>@<domain> or <token>+<anything>@<domain>; anything else is refused.
Messages are grouped into sources by List-Id (or sender address when there is none).

Substack publications (List-Id <x.substack.com>) are delivered either by RSS or by email, never both:
if the publication's source is a feed, its emails are discarded; if it is an email source (a paid
subscription, whose feed would be truncated), they are stored. The Sources page switches between the two.

Any other sender is unapproved when first seen: its mail is stored but shown under "Other mail", not in
the feed, until the sender is approved on the Sources page. Substack's own account mail (sign-in links,
receipts) has no publication List-Id, so it is treated the same way.
"""
from __future__ import annotations

import email
import email.policy
import hashlib
import html as htmllib
import re
import secrets
import sqlite3
import time
import traceback
import unicodedata
from datetime import datetime
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime

from aiosmtpd.controller import Controller
from lxml import html as lxml_html
from aiosmtpd.smtp import SMTP, Envelope, Session

from . import content, db
from .config import Config

MAX_MESSAGE_BYTES = 20 * 1024 * 1024


def is_ours(rcpt: str, cfg: Config) -> bool:
    """Whether mail to `rcpt` is accepted: the token, with or without a +tag, at our domain."""
    local, _, domain = rcpt.lower().rpartition("@")
    return domain == cfg.mail_domain.lower() and local.partition("+")[0] == cfg.mail_token.lower()


def source_for(conn: sqlite3.Connection, msg: EmailMessage) -> int | None:
    """The source a message belongs to, created if new; None if the message should be discarded."""
    from_name, from_addr = parseaddr(str(msg["From"]))
    list_id = parseaddr(str(msg["List-Id"]))[1].lower() if msg["List-Id"] else None
    if list_id is not None and list_id.endswith(".substack.com"):
        row = conn.execute("SELECT id, kind FROM sources WHERE substack = ?", (list_id,)).fetchone()
        if row is not None:
            return row["id"] if row["kind"] == "email" else None
        return db.get_or_create_source(conn, kind="email", key=f"https://{list_id}/feed", title=from_name or list_id,
                                       substack=list_id)
    return db.get_or_create_source(conn, kind="email", key="mail:" + (list_id or from_addr.lower()),
                                   title=from_name or from_addr, approved=False)


# Substack's post emails set the subtitle under the title as an element of class "subtitle".
SUBSTACK_SUBTITLE = re.compile(r'<(h[1-6]|p|div)\b[^>]*\bclass="(?:[^"]*\s)?subtitle(?:\s[^"]*)?"[^>]*>(.*?)</\1>',
                               re.IGNORECASE | re.DOTALL)


# Bloomberg's Money Stuff (Matt Levine), received directly or forwarded. The email wraps the column in a
# hidden preview line, "Read in browser", a masthead, sponsor images and tracking pixels, and ends with social
# icons and legal text; its footnotes are plain anchors. Only the column is kept, with its footnotes rewritten
# in Substack's markup so they become margin notes like any other footnotes.
MONEY_STUFF = "subscribed to Bloomberg\u2019s Money Stuff newsletter"
FOOTNOTE_ID = re.compile(r"^#?(?:m_-?\d+_)?footnote-(\d+)$")  # Gmail prefixes forwarded ids with m_<n>_


def money_stuff_html(raw: str) -> str | None:
    if MONEY_STUFF not in raw:
        return None
    start, end = raw.find("<h3"), raw.find("Follow Us")
    if start < 0 or end < start:
        return None
    root = lxml_html.fragment_fromstring(raw[start:end], create_parent="div")
    for img in root.xpath("//img"):
        if img.get("width") == "1" or img.get("height") == "1" or "sli.bloomberg.com" in (img.get("src") or ""):
            img.drop_tree()
    # An image that is all there is to a link is a promotion (the column's own charts are not links).
    for a in root.xpath("//a[.//img]"):
        if not "".join(a.itertext()).strip():
            a.drop_tree()
    for a in root.xpath('//sup/a[contains(@href, "footnote-")]'):
        m = FOOTNOTE_ID.match(a.get("href", ""))
        if not m:
            continue
        n = m.group(1)
        mark = lxml_html.Element("a", {"class": "footnote-anchor", "href": f"#footnote-{n}", "id": f"footnote-anchor-{n}"})
        mark.text = n
        sup = a.getparent()
        mark.tail = sup.tail
        sup.getparent().replace(sup, mark)
    # Each footnote is a div holding an empty <a name="footnote-N"> and the note's paragraphs.
    for target in root.xpath('//a[contains(@name, "footnote-")]'):
        m = FOOTNOTE_ID.match(target.get("name", ""))
        div = next((d for d in target.iterancestors("div")), None)
        if not m or div is None or div is root:
            continue
        n = m.group(1)
        target.drop_tree()
        first_p = div.find(".//p")
        if first_p is not None and first_p.text:
            first_p.text = re.sub(rf"^\s*\[{n}\]\s*", "", first_p.text)
        note = lxml_html.Element("div", {"class": "footnote-content"})
        note.text, div.text = div.text, None
        for child in list(div):
            note.append(child)
        number = lxml_html.Element("a", {"class": "footnote-number", "id": f"footnote-{n}", "href": f"#footnote-anchor-{n}"})
        number.text = n
        div.attrib.clear()
        div.set("class", "footnote")
        div.append(number)
        div.append(note)
    return lxml_html.tostring(root, encoding="unicode")


# A Substack post email wraps the post in a hidden preview line, "View in browser", a gift banner, the title
# and author over again, like/comment/share buttons, and a footer. Inside all that, the post itself is one
# <div class="body markup">, in nearly the markup of the web post but laid out with tables, as email is.
SUBSTACK_BODY = '//div[contains(concat(" ", normalize-space(@class), " "), " markup ")][not(ancestor::*[contains(@class, "postscript")])]'


TWEET_DATE = re.compile(r"· (\w{3} \d{1,2}, \d{4})")


def has_class(name: str) -> str:
    return f'contains(concat(" ", normalize-space(@class), " "), " {name} ")'


def tweet_from_email(table: lxml_html.HtmlElement) -> content.Tweet:
    """A tweet as Substack's emails draw it: a table linked to the tweet, holding in turn the avatar, the
    name, the handle, the text, any pictures, a quoted tweet ("Name @handle", then its text) if there is
    one, and a line of time, date and views ("11:44 PM · Dec 8, 2026 · 28.3K Views")."""
    name, handle, text, *rest = (" ".join(div.text_content().split()) for div in table.xpath(".//td/div"))
    quoted = None
    if len(rest) > 1 and not TWEET_DATE.search(rest[0]):
        who, _, quoted_handle = rest[0].rpartition(" @")
        quoted = content.Tweet(name=who, handle=quoted_handle, text=rest[1])
    date = next((m.group(1) for m in map(TWEET_DATE.search, rest) if m), None)
    return content.Tweet(
        name=name, handle=handle.removeprefix("@"), text=text, url=next(iter(table.xpath(".//a/@href")), None),
        date=f"{datetime.strptime(date, '%b %d, %Y'):%B %-d, %Y}" if date else "",
        photos=table.xpath(f'.//img[not({has_class("custom-css-email-avatar")})]/@src'), quoted=quoted,
    )


def substack_post_html(raw: str) -> tuple[str, str | None] | None:
    """The post inside a Substack post email, in the web post's markup, and the post's address. None for other mail."""
    root = lxml_html.fromstring(raw)
    bodies = root.xpath(SUBSTACK_BODY)
    if not bodies:
        return None
    title_link = root.xpath(f'//h1[{has_class("post-title")}]//a/@href')
    for body in bodies:
        # Buttons (Share, Subscribe, Leave a comment), the subscribe box and the paywall marker.
        for el in body.xpath(f'.//*[{has_class("button-wrapper")} or {has_class("subscription-widget-wrap")} or {has_class("paywall-jump")}]'):
            el.drop_tree()
        # An image is a table inside a figure; the web post has just the linked image and its caption.
        for box in body.xpath(f'.//div[{has_class("captioned-image-container-static")}]'):
            box.set("class", "captioned-image-container")
            for table in box.xpath(f'.//table[{has_class("image-wrapper")}]'):
                picture = table.xpath('.//a[.//img] | .//img[not(ancestor::a)]')
                if picture:
                    picture[0].tail = None
                    table.getparent().replace(table, picture[0])
        # A footnote's mark and number are plain text; as links to each other they become margin notes.
        for mark in body.xpath('.//*[contains(@class, "footnote-anchor")]'):
            n = unicodedata.normalize("NFKC", "".join(mark.itertext()).strip())  # the mark is a superscript digit
            if n.isdigit():
                link = lxml_html.Element("a", {"class": "footnote-anchor", "href": f"#footnote-{n}", "id": f"footnote-anchor-{n}"})
                link.text, link.tail = n, mark.tail
                mark.getparent().replace(mark, link)
        for number in body.xpath(f'.//div[{has_class("footnote")}]/*[{has_class("footnote-number")}]'):
            n = "".join(number.itertext()).strip()
            if n.isdigit():
                link = lxml_html.Element("a", {"class": "footnote-number", "id": f"footnote-{n}", "href": f"#footnote-anchor-{n}"})
                link.text, link.tail = n, number.tail
                number.getparent().replace(number, link)
        for tweet in body.xpath(f'.//table[{has_class("twitter-embed")}]'):
            try:
                box = lxml_html.fragment_fromstring(tweet_from_email(tweet).html(), create_parent="div")
            except ValueError:
                continue  # not laid out as expected: left to be flattened like any other table
            box.set("class", "twitter-embed")
            box.tail = tweet.tail
            tweet.getparent().replace(tweet, box)
        # A poll: the question, then each answer as its link (following one casts the vote).
        for poll in body.xpath(f'.//table[{has_class("poll-embed")}]'):
            box = lxml_html.Element("div", {"class": "poll-embed"})
            question = lxml_html.Element("p")
            question.text = " ".join("".join(poll.xpath(f'.//*[{has_class("poll-question")}]//text()')).split())
            box.append(question)
            answers = lxml_html.Element("ul")
            for vote in poll.xpath(f'.//a[{has_class("poll-vote-link")}]'):
                item = lxml_html.Element("li")
                link = lxml_html.Element("a", {"href": vote.get("href", "")})
                link.text = " ".join("".join(vote.itertext()).split())
                item.append(link)
                answers.append(item)
            box.append(answers)
            box.tail = poll.tail
            poll.getparent().replace(poll, box)
        for embed in body.xpath('.//div[contains(@class, "digestPostEmbed")]'):
            embed.set("class", "digest-post-embed")
        # What tables remain are layout: each cell's contents become a block of their own.
        for cell in body.xpath(".//td | .//th"):
            if len(cell) or (cell.text or "").strip():
                cell.tag = "div"
                cell.attrib.clear()
            else:
                cell.drop_tree()
        for tag in ("tr", "tbody", "thead", "table"):
            for el in body.xpath(f".//{tag}"):
                el.drop_tag()
        body.tag = "div"
        body.attrib.clear()
    return "".join(lxml_html.tostring(body, encoding="unicode") for body in bodies), (title_link[0] if title_link else None)


def ingest(conn: sqlite3.Connection, raw: bytes) -> None:
    """Store a spooled message as an item, unless its sender's mail is discarded."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(msg, EmailMessage)
    from_name, from_addr = parseaddr(str(msg["From"]))
    source_id = source_for(conn, msg)
    if source_id is None:
        return
    if conn.execute("SELECT muted FROM sources WHERE id = ?", (source_id,)).fetchone()["muted"]:
        return  # unsubscribed in the reader

    body = msg.get_body(preferencelist=("html", "plain"))
    raw_html: str | None = None
    if body is None:
        html = "<p><em>(This message had no text body.)</em></p>"
    elif body.get_content_type() == "text/html":
        html = raw_html = body.get_content()
        column = money_stuff_html(raw_html)
        if column is not None:
            # Forwarded issues are filed with the ones Bloomberg sends, under Matt Levine's name.
            html, from_name = column, "Matt Levine at Bloomberg Opinion"
            source_id = db.get_or_create_source(conn, kind="email", key="mail:noreply@news.bloomberg.com", title="Bloomberg")
            if conn.execute("SELECT muted FROM sources WHERE id = ?", (source_id,)).fetchone()["muted"]:
                return
    else:
        html = "<pre>" + htmllib.escape(body.get_content()) + "</pre>"

    subtitle = ""
    url = parseaddr(str(msg["List-Post"]))[1] if str(msg["List-Post"] or "").startswith("<http") else None
    if raw_html is not None and conn.execute("SELECT substack FROM sources WHERE id = ?", (source_id,)).fetchone()["substack"]:
        match = SUBSTACK_SUBTITLE.search(raw_html)
        if match:
            subtitle = content.subtitle_of(match.group(2), "", str(msg["Subject"] or ""), substack=True)
        post = substack_post_html(raw_html)
        if post is not None:
            html, url = post[0], post[1] or url

    subject = str(msg["Subject"] or "(no subject)")
    if raw_html is not None and MONEY_STUFF in raw_html:
        subject = re.sub(r"^(?:(?:Fwd?|FW):\s*)+", "", subject, flags=re.IGNORECASE)
    date = msg["Date"]
    published = int(parsedate_to_datetime(str(date)).timestamp()) if date else int(time.time())
    guid = str(msg["Message-ID"]) if msg["Message-ID"] else hashlib.sha256(raw).hexdigest()
    db.add_item(conn, source_id=source_id, guid=guid, url=url, title=subject, author=from_name or from_addr,
                published=published, html=html, raw_html=raw_html, subtitle=subtitle)


class Handler:
    """Accepts mail for our address and writes it to the spool directory; the web process ingests it.

    This process deliberately knows nothing about the database or how mail is filed, so changes to
    that logic never require restarting it (it runs as a system unit, which needs sudo).
    """

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    async def handle_RCPT(
        self, server: SMTP, session: Session, envelope: Envelope, address: str, rcpt_options: list[str]
    ) -> str:
        if not is_ours(address, self.cfg):
            return "550 No such mailbox"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server: SMTP, session: Session, envelope: Envelope) -> str:
        message = envelope.content
        assert isinstance(message, bytes)
        name = f"{time.time_ns()}-{secrets.token_hex(4)}"
        partial = self.cfg.spool_dir / f"{name}.partial"
        partial.write_bytes(message)
        partial.rename(self.cfg.spool_dir / f"{name}.eml")
        return "250 Message accepted"


def serve(cfg: Config, host: str, port: int) -> Controller:
    cfg.spool_dir.mkdir(parents=True, exist_ok=True)
    controller = Controller(Handler(cfg), hostname=host, port=port, data_size_limit=MAX_MESSAGE_BYTES)
    controller.start()
    return controller


def ingest_spool(conn: sqlite3.Connection, cfg: Config) -> int:
    """File every spooled message, oldest first. A message that can't be parsed is moved to spool/failed."""
    cfg.spool_dir.mkdir(parents=True, exist_ok=True)
    done = 0
    for path in sorted(cfg.spool_dir.glob("*.eml")):
        try:
            ingest(conn, path.read_bytes())
        except Exception:
            # One malformed message must not block the mail behind it; keep it for inspection.
            traceback.print_exc()
            failed = cfg.spool_dir / "failed"
            failed.mkdir(exist_ok=True)
            path.rename(failed / path.name)
            continue
        path.unlink()
        done += 1
    return done
