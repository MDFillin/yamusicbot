"""Разбор ссылок на music.yandex.*"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

_HOST = r"(?:https?://)?music\.yandex\.(?:ru|com|by|kz|uz)"

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("track", re.compile(_HOST + r"/album/(?P<album>\d+)/track/(?P<track>\d+)")),
    ("track", re.compile(_HOST + r"/track/(?P<track>\d+)")),
    ("album", re.compile(_HOST + r"/album/(?P<album>\d+)")),
    ("playlist", re.compile(_HOST + r"/users/(?P<owner>[^/?#\s]+)/playlists/(?P<kind>\d+)")),
    ("playlist_uuid", re.compile(_HOST + r"/playlists/(?P<uuid>[\w.\-]+)")),
    ("artist", re.compile(_HOST + r"/artist/(?P<artist>\d+)")),
]

LinkKind = Literal["track", "album", "playlist", "playlist_uuid", "artist"]


@dataclass(frozen=True)
class YMLink:
    kind: LinkKind
    track: str | None = None
    album: str | None = None
    owner: str | None = None
    playlist_kind: str | None = None
    uuid: str | None = None
    artist: str | None = None


def parse_link(text: str) -> YMLink | None:
    for kind, pattern in _PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        g = m.groupdict()
        return YMLink(
            kind=kind,  # type: ignore[arg-type]
            track=g.get("track"),
            album=g.get("album"),
            owner=g.get("owner"),
            playlist_kind=g.get("kind"),
            uuid=g.get("uuid"),
            artist=g.get("artist"),
        )
    return None


# ---------- ссылки YouTube / YouTube Music ----------

YtmLinkKind = Literal["track", "playlist", "album", "artist"]

_YTM_PATTERNS: list[tuple[YtmLinkKind, re.Pattern[str]]] = [
    ("track", re.compile(r"(?:https?://)?(?:music\.|www\.|m\.)?youtube\.com/watch\?[^\s#]*\bv=(?P<id>[\w\-]{11})")),
    ("track", re.compile(r"(?:https?://)?youtu\.be/(?P<id>[\w\-]{11})")),
    ("playlist", re.compile(r"(?:https?://)?(?:music\.|www\.)?youtube\.com/playlist\?[^\s#]*\blist=(?P<id>[\w\-]+)")),
    ("album", re.compile(r"(?:https?://)?music\.youtube\.com/browse/(?P<id>MPREb_[\w\-]+)")),
    ("artist", re.compile(r"(?:https?://)?music\.youtube\.com/channel/(?P<id>UC[\w\-]+)")),
]


@dataclass(frozen=True)
class YtmLink:
    kind: YtmLinkKind
    id: str


def parse_ytm_link(text: str) -> YtmLink | None:
    for kind, pattern in _YTM_PATTERNS:
        m = pattern.search(text)
        if m:
            return YtmLink(kind=kind, id=m.group("id"))
    return None
