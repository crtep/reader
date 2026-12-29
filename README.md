# Reader

A personal reader for one person: RSS feeds, newsletters by email, YouTube channels as audio podcasts,
and saved links, in one list, set like a printed page. Python, SQLite, server-rendered HTML, one
stylesheet and one script.

- **RSS and Atom.** Paste a feed or a site's address. Substack posts cut off by a paywall are filed
  apart from the feed.
- **Email.** The reader has an address of its own and receives mail directly. Each mailing list becomes
  a source; a new sender waits for approval. A Substack you pay for can be switched from its feed to
  its emails, which carry the whole post.
- **YouTube.** Paste a channel, video or playlist link. New uploads are found through YouTube's own
  feeds; the audio is fetched with yt-dlp and played in the reader, or in a podcast app through a
  feed per channel.
- **Reading.** Baskerville with true small capitals, old-style figures, footnotes as margin notes,
  tweets written out as quotations, and no sidebar.

## Layout

| | |
|---|---|
| `reader/web.py` | routes and background tasks |
| `reader/feeds.py` | finding and polling feeds, OPML import |
| `reader/mail.py` | SMTP receiver; turns messages into posts |
| `reader/podcasts.py` | YouTube channels as podcasts |
| `reader/extract.py` | save-a-link |
| `reader/content.py` | sanitizing HTML; excerpts, subtitles, tweets |
| `reader/db.py` | schema and storage |
| `reader/templates/`, `reader/static/` | the whole UI |

## Run locally

Set the variables in `deploy/env.example` (`uv run reader set-password` prints the password line), then

    uv run reader web --port 8765

Keys: `j`/`k` move through the list and `o` opens; in an article `u` goes back, `m` marks unread,
`s` stars and `v` opens the original.

## Run on a server

The site is two processes that share a SQLite file and a spool directory.

- **Web**: the user unit `deploy/reader.service`, behind a reverse proxy. Code in `~/reader`, data and
  `.env` in `~/reader-data`.
- **Mail**: a system unit on port 25, installed with the proxy site by
  `sudo sh deploy/install-root.sh read.example.com`. It only writes messages to the spool; the web
  process files them. DNS: `read.example.com` A/AAAA to the server, and
  `read.example.com MX 10 read.example.com.`

`~/reader` on the server is a git repo with the same history as the working copy. Deploy with
`deploy/push.sh`: a `git push` into the server's repo (the remote named `server`, with
`receive.denyCurrentBranch=updateInstead` set there), which refuses if the server has uncommitted or
unpulled work. `deploy/pull.sh` commits the server's edits and merges them back.

## Fonts

[Baskervville](https://github.com/anrt-type/ANRT-Baskervville) by ANRT, under the SIL Open Font
License (`reader/static/fonts/OFL.txt`).
