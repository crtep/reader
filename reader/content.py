"""The HTML of posts: sanitizing it for display, and reading plain text (excerpts, subtitles, word counts) out of it."""
from __future__ import annotations

import html as htmllib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime

import nh3

ALLOWED_TAGS = nh3.ALLOWED_TAGS | {"figure", "figcaption", "picture", "source", "audio", "video", "iframe"}
ALLOWED_ATTRIBUTES = {
    **nh3.ALLOWED_ATTRIBUTES,
    # Class names are kept so the stylesheet can dress Substack's footnotes, captions, pull quotes and
    # embeds. Ids are kept only for footnotes (see keep_attribute), so their links jump back and forth.
    "*": {"class", "id"},
    "img": {"src", "srcset", "alt", "title", "width", "height"},
    "source": {"src", "srcset", "type", "media"},
    "audio": {"src", "controls"},
    "video": {"src", "controls", "poster"},
    "iframe": {"src", "width", "height", "allowfullscreen"},
    "td": {"colspan", "rowspan", "align"},
    "th": {"colspan", "rowspan", "align"},
}

# Substack's preformatted blocks (mostly poems) carry an editor's label that its own stylesheet hides.
PREFORMATTED_LABEL = re.compile(
    r'(<div class="preformatted-block">)\s*Text within this block will maintain its original spacing when published')


def keep_attribute(tag: str, attribute: str, value: str) -> str | None:
    if attribute == "id" and not value.startswith("footnote-"):
        return None  # any other id could collide with the page's own ids
    return value


def sanitize(html: str) -> str:
    clean = nh3.clean(expand_tweets(html), tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRIBUTES,
                      attribute_filter=keep_attribute,
                      clean_content_tags={"script", "style", "title"},  # an email's <title> is not text
                      link_rel="noopener noreferrer")
    return PREFORMATTED_LABEL.sub(r"\1", clean)


# ---- Tweets ----

@dataclass(frozen=True)
class Tweet:
    """A tweet embedded in a post, as plain text. Substack's feeds and emails each carry one differently."""
    name: str
    handle: str  # without the @
    text: str
    url: str | None = None
    date: str = ""  # as displayed: "December 23, 2026"
    photos: list[str] = field(default_factory=list)  # image addresses; a video is its preview frame
    quoted: Tweet | None = None

    def html(self) -> str:
        """The tweet set as a quotation: who, what they wrote, pictures, the tweet it answers, and a dated link."""
        escape = htmllib.escape
        text = URL_IN_TEXT.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', escape(self.text.strip(), quote=False))
        parts = [f'<p class="tweet-author">{escape(self.name)} <span class="tweet-handle">@{escape(self.handle)}</span></p>',
                 f'<p class="tweet-text">{text.replace("\n", "<br>")}</p>']
        parts += [f'<p class="tweet-photo"><img src="{escape(photo)}" alt=""></p>' for photo in self.photos]
        if self.quoted is not None:
            parts.append(f'<blockquote class="tweet-quoted">{self.quoted.html()}</blockquote>')
        if self.url is not None:
            parts.append(f'<p class="tweet-date"><a href="{escape(self.url)}">{escape(self.date) or "View on X"}</a></p>')
        return "".join(parts)


URL_IN_TEXT = re.compile(r"https?://[^\s<>\"]+")
# In a Substack feed a tweet is an empty <div class="twitter-embed"> whose data-attrs attribute holds the
# tweet as JSON, for the web page's script to draw. Sanitizing drops data-attrs, so the tweet is written
# out as HTML first.
TWEET_EMBED = re.compile(r'<div class="twitter-embed" data-attrs="([^"]*)"[^>]*>')


def tweet_from_feed(attrs: dict[str, object]) -> Tweet:
    """A tweet from Substack's data-attrs. Its strings are HTML-escaped; a quoted tweet has no address or date."""
    quoted, date = attrs.get("quoted_tweet"), attrs.get("date")
    return Tweet(
        name=htmllib.unescape(str(attrs["name"])), handle=str(attrs["username"]),
        text=htmllib.unescape(str(attrs["full_text"])),
        url=str(attrs["url"]) if "url" in attrs else None,
        date=f"{datetime.fromisoformat(str(date)):%B %-d, %Y}" if date else "",
        photos=[str(photo["img_url"]) for photo in attrs.get("photos") or []],  # type: ignore[union-attr]
        quoted=tweet_from_feed(quoted) if isinstance(quoted, dict) and quoted else None,
    )


def expand_tweets(html: str) -> str:
    return TWEET_EMBED.sub(
        lambda m: '<div class="twitter-embed">' + tweet_from_feed(json.loads(htmllib.unescape(m.group(1)))).html(), html)


# ---- Plain text ----

BLOCK_TAG = re.compile(r"</?(?:p|div|br|li|ul|ol|h[1-6]|blockquote|tr|td|th|table|figure|figcaption|pre|hr)\b",
                       re.IGNORECASE)


def plain_text(html: str) -> str:
    """The text of some HTML on one line. Block boundaries become spaces so paragraphs and list items don't run together."""
    spaced = BLOCK_TAG.sub(lambda m: " " + m.group(0), html)
    return " ".join(htmllib.unescape(nh3.clean(spaced, tags=set())).split())


def excerpt_of(html: str) -> str:
    return plain_text(html)[:280]


def word_count(html: str) -> int:
    return len(plain_text(html).split())


# A Substack feed entry that is cut off for non-paying readers ends with a "Read more" link to the post.
PAYWALL_TAIL = re.compile(r"Read more\s*</a>\s*</p>\s*$")


def is_paywalled(html: str) -> bool:
    return PAYWALL_TAIL.search(html) is not None


TRUNCATED = re.compile(r"(\.\.\.|…|\[…\]|\[\.\.\.\]|Read more|Continue reading.*)$", re.IGNORECASE)


def subtitle_of(summary: str, body_html: str, title: str, *, substack: bool = False) -> str:
    """A feed entry's summary (or a page's description) as a subtitle, or '' when it is only an excerpt.

    A summary that repeats the opening of the body is an excerpt (Substack does this for posts without a
    subtitle), unless the body is only a stub such as a paywall teaser: then the summary is all there is.
    `substack` allows a summary that looks cut off by a "Read more" tail (Substack teasers end with one).
    """
    text = plain_text(summary)
    if not re.search(r"\w", text) or len(text) > 300 or text.casefold() == title.strip().casefold():
        return ""
    if TRUNCATED.search(text) and not substack:
        return ""
    body = plain_text(body_html)
    if body.casefold().startswith(text[:60].casefold()) and len(body) > len(text) + 20:
        return ""
    return text
