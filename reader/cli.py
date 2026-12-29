"""Command line: `reader web`, `reader smtp`, `reader set-password`, `reader import-opml`, `reader poll`."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import secrets
import signal
from pathlib import Path

import uvicorn

from . import config, db, feeds, mail, web


def main() -> None:
    parser = argparse.ArgumentParser(prog="reader")
    sub = parser.add_subparsers(dest="command", required=True)

    p_web = sub.add_parser("web", help="run the web UI and feed poller")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, required=True)

    p_smtp = sub.add_parser("smtp", help="run the SMTP receiver for newsletters")
    p_smtp.add_argument("--host", default="")
    p_smtp.add_argument("--port", type=int, required=True)

    sub.add_parser("set-password", help="prompt for a password and print the READER_PASSWORD_HASH line")

    p_opml = sub.add_parser("import-opml", help="register every feed in an OPML file")
    p_opml.add_argument("file", type=Path)

    sub.add_parser("poll", help="fetch all feeds once")

    args = parser.parse_args()
    if args.command == "set-password":
        password = getpass.getpass("New reader password: ")
        if getpass.getpass("Again: ") != password:
            raise SystemExit("Passwords differ.")
        print("READER_PASSWORD_HASH=" + web.hash_password(password, secrets.token_bytes(16)))
        return

    cfg = config.load()
    if args.command == "web":
        uvicorn.run(web.create_app(), host=args.host, port=args.port, proxy_headers=True)
    elif args.command == "smtp":
        mail.serve(cfg, args.host, args.port)
        signal.sigwait({signal.SIGINT, signal.SIGTERM})
    elif args.command == "import-opml":
        print(f"{feeds.import_opml(db.connect(cfg.db_path), args.file.read_bytes())} feeds added")
    elif args.command == "poll":
        asyncio.run(feeds.poll_all(db.connect(cfg.db_path)))
