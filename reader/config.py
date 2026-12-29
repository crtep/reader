"""Configuration, read from environment variables (see deploy/env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    db_path: Path
    secret: str  # signs session cookies
    password_hash: str  # "scrypt$<salt hex>$<hash hex>", written by `reader set-password`
    mail_domain: str  # e.g. read.example.com
    mail_token: str  # local part that mail must be addressed to (a +tag after it is allowed)
    base_url: str  # e.g. https://read.example.com
    poll_minutes: int
    spool_dir: Path  # the SMTP receiver drops messages here; the web process reads them in
    pod_dir: Path  # podcast audio files, <slug>/<video id>.m4a
    pod_token: str  # secret path segment of the podcast URLs (podcast apps can't log in)
    pod_feed_dir: Path  # each podcast feed is also written here as <slug>/feed.xml (a web-served directory)
    ytdlp: Path
    ffmpeg: Path
    yt_proxy: str  # proxy URL for yt-dlp; empty for a direct connection
    yt_exit_nodes: tuple[str, ...]  # Tailscale exit nodes to rotate through when YouTube bot-checks; may be empty
    ts_socket: Path  # socket of the tailscaled that provides the proxy

    @property
    def mail_address(self) -> str:
        return f"{self.mail_token}@{self.mail_domain}"


def load() -> Config:
    env = os.environ
    return Config(
        db_path=Path(env["READER_DB"]),
        secret=env["READER_SECRET"],
        password_hash=env["READER_PASSWORD_HASH"],
        mail_domain=env["READER_MAIL_DOMAIN"],
        mail_token=env["READER_MAIL_TOKEN"],
        base_url=env["READER_BASE_URL"].rstrip("/"),
        poll_minutes=int(env["READER_POLL_MINUTES"]),
        spool_dir=Path(env["READER_SPOOL"]),
        pod_dir=Path(env["READER_POD_DIR"]),
        pod_token=env["READER_POD_TOKEN"],
        pod_feed_dir=Path(env["READER_POD_FEED_DIR"]),
        ytdlp=Path(env["READER_YTDLP"]),
        ffmpeg=Path(env["READER_FFMPEG"]),
        yt_proxy=env["READER_YT_PROXY"],
        yt_exit_nodes=tuple(node for node in env["READER_YT_EXIT_NODES"].split(",") if node),
        ts_socket=Path(env["READER_TS_SOCKET"]),
    )
