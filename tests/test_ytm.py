"""Тесты режима YouTube Music: хранилище, авторизация, клиент, ссылки и Mini App API."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from aiogram import Bot
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from bot.accounts import Accounts
from bot.config import Config
from bot.links import parse_ytm_link
from bot.lyrics import parse_lrc
from bot.storage import Storage
from bot.web.app import create_app
from bot.ytm import YouTubeMusic, YtmUploadNotSupportedError, _write_netscape_cookies
from bot.ytm_accounts import YtmAccounts, YtmLoginError, parse_browser_headers

TOKEN = "42:TEST-TOKEN"
USER_ID = 101
FAKE_MP3 = b"\xff\xfb\x90\x64" + bytes(range(256)) * 40


def _headers(user_id: int = USER_ID) -> dict[str, str]:
    fields = {
        "auth_date": str(int(time.time())),
        "query_id": "AAE",
        "user": json.dumps({"id": user_id, "first_name": "Andrey"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return {"X-Telegram-Init-Data": urlencode(fields)}


class FakeYTMusicRaw:
    """Поддельный синхронный клиент ytmusicapi.YTMusic для тестов без сети."""

    def __init__(self) -> None:
        self.liked = [
            {
                "videoId": "dQw4w9WgXcQ",
                "title": "Never Gonna Give You Up",
                "artists": [{"name": "Rick Astley", "id": "UC_rick"}],
                "album": {"name": "Whenever You Need Somebody", "id": "MPREb_alb1"},
                "duration_seconds": 213,
                "thumbnails": [{"url": "https://lh3.googleusercontent.com/abc=w120-h120", "width": 120, "height": 120}],
            }
        ]
        self.playlists_data = [
            {
                "playlistId": "PL_test_1",
                "title": "Мой YTM",
                "count": "1",
                "thumbnails": [{"url": "https://lh3.googleusercontent.com/pl=w226-h226", "width": 226, "height": 226}],
            }
        ]
        self.playlist_items: dict[str, list[dict[str, Any]]] = {
            "PL_test_1": [
                {
                    "videoId": "abc12345678",
                    "setVideoId": "SET_VID_1",
                    "title": "Track One",
                    "artists": [{"name": "Artist One", "id": "UC_a1"}],
                    "duration": "3:15",
                }
            ],
            "OLAK5uy_daft": [
                {
                    "videoId": f"daft_{i:02d}",
                    "title": f"Daft Track {i}",
                    "artists": [{"name": "Daft Punk", "id": "UC_daft"}],
                    "duration": "3:00",
                }
                for i in range(8)
            ],
        }
        self.uploads: list[dict[str, Any]] = []
        self.rated: list[tuple[str, str]] = []
        self.removed: list[tuple[str, list[dict[str, str]]]] = []
        self.deleted_uploads: list[str] = []

    def get_account_info(self) -> dict[str, Any]:
        return {"accountName": "Andrey YT"}

    def get_liked_songs(self, limit: int | None = 500) -> dict[str, Any]:
        tracks = self.liked if limit is None else self.liked[:limit]
        return {"trackCount": 4552, "tracks": list(tracks)}

    def get_library_playlists(self, limit: int = 100) -> list[dict[str, Any]]:
        return list(self.playlists_data[:limit])

    def get_library_upload_songs(self, limit: int = 500) -> list[dict[str, Any]]:
        return list(self.uploads[:limit])

    def get_playlist(self, pid: str, limit: int | None = 500) -> dict[str, Any]:
        items = self.playlist_items.get(pid, [])
        sliced = items if limit is None else items[:limit]
        return {
            "title": "Мой YTM",
            "trackCount": len(items),
            "tracks": list(sliced),
        }

    def get_artist(self, channel_id: str) -> dict[str, Any]:
        return {
            "name": "Daft Punk",
            "thumbnails": [{"url": "https://lh3.googleusercontent.com/daft=w226-h226", "width": 226, "height": 226}],
            "songs": {
                "browseId": "VLOLAK5uy_daft",
                "results": self.playlist_items["OLAK5uy_daft"][:5],
            },
            "albums": {
                "results": [{"browseId": "MPREb_ram", "title": "Random Access Memories", "year": "2013"}],
            },
            "singles": {
                "results": [{"browseId": "MPREb_getlucky", "title": "Get Lucky", "year": "2013"}],
            },
        }

    def get_song(self, video_id: str) -> dict[str, Any]:
        return {
            "videoDetails": {"videoId": video_id, "title": "Track One", "author": "Artist One", "lengthSeconds": "195"},
            "playabilityStatus": {"status": "OK"},
        }

    def search(self, query: str, filter: str = "songs", limit: int = 20) -> list[dict[str, Any]]:
        if filter == "songs":
            return list(self.liked)
        if filter == "albums":
            return [{"browseId": "MPREb_alb1", "title": "Album 1", "artists": [{"name": "Rick"}], "year": "1987"}]
        if filter == "artists":
            return [{"browseId": "UC_rick", "artist": "Rick Astley"}]
        if filter == "community_playlists":
            return list(self.playlists_data)
        return []

    def rate_song(self, video_id: str, rating: str) -> None:
        self.rated.append((video_id, rating))

    def create_playlist(self, title: str, description: str = "", privacy: str = "PRIVATE") -> str:
        pid = f"PL_new_{len(self.playlists_data) + 1}"
        self.playlists_data.append({"playlistId": pid, "title": title, "count": "0"})
        self.playlist_items[pid] = []
        return pid

    def edit_playlist(self, pid: str, title: str = "") -> None:
        for p in self.playlists_data:
            if p["playlistId"] == pid:
                p["title"] = title

    def delete_playlist(self, pid: str) -> None:
        self.playlists_data = [p for p in self.playlists_data if p["playlistId"] != pid]

    def add_playlist_items(self, pid: str, video_ids: list[str], duplicates: bool = True) -> None:
        for vid in video_ids:
            self.playlist_items.setdefault(pid, []).append({"videoId": vid, "title": vid, "setVideoId": f"SET_{vid}"})

    def get_home(self, limit: int = 4) -> list[dict[str, Any]]:
        return [
            {
                "title": "Быстрый старт",
                "contents": [
                    {"playlistId": "LM", "title": "Мне нравится", "thumbnails": []},
                    {"playlistId": "RDAMVMdQw4w9WgXcQ", "title": "Авто-радио", "thumbnails": []},
                    {
                        "playlistId": "RDTMAK5uy_super",
                        "title": "Мой супермикс",
                        "description": "Rick Astley и другие",
                        "thumbnails": [
                            {"url": "https://lh3.googleusercontent.com/mix=w226-h226", "width": 226, "height": 226}
                        ],
                    },
                    {
                        "playlistId": "PL_mix_extra",
                        "title": "Подборка дня",
                        "thumbnails": [
                            {"url": "https://lh3.googleusercontent.com/pl2=w226-h226", "width": 226, "height": 226}
                        ],
                    },
                ],
            }
        ]

    def get_watch_playlist(
        self,
        videoId: str | None = None,
        playlistId: str | None = None,
        radio: bool = False,
        limit: int = 25,
    ) -> dict[str, Any]:
        return {
            "playlistId": playlistId or f"RDAMVM{videoId or 'x'}",
            "lyrics": "MPLYt_test",
            "tracks": [
                {
                    "videoId": "rad_1",
                    "title": "Radio Track One",
                    "artists": [{"name": "Radio Artist", "id": "UC_rad"}],
                    "length": "3:45",
                    "thumbnail": [
                        {"url": "https://lh3.googleusercontent.com/rad=w120-h120", "width": 120, "height": 120}
                    ],
                },
                {
                    "videoId": "rad_2",
                    "title": "Radio Track Two",
                    "artists": [{"name": "Radio Artist", "id": "UC_rad"}],
                    "length": "4:05",
                    "thumbnail": [
                        {"url": "https://lh3.googleusercontent.com/rad2=w120-h120", "width": 120, "height": 120}
                    ],
                },
            ][:limit],
        }

    def get_lyrics(self, browseId: str, timestamps: bool = False) -> dict[str, Any]:
        if timestamps:
            raise RuntimeError("timestamps not supported")
        return {
            "lyrics": "Never gonna give you up\nNever gonna let you down",
            "source": "TestYTM",
            "hasTimestamps": False,
        }

    def remove_playlist_items(self, pid: str, videos: list[dict[str, str]]) -> None:
        self.removed.append((pid, videos))

    def upload_song(self, filepath: str) -> str:
        assert Path(filepath).exists()
        self.uploads.append({"videoId": "UP_1", "title": Path(filepath).stem, "entityId": "ENT_1"})
        return "STATUS_SUCCEEDED"

    def delete_upload_entity(self, entity_id: str) -> None:
        self.deleted_uploads.append(entity_id)
        self.uploads = [u for u in self.uploads if u.get("entityId") != entity_id]


# ---------- 1. Storage & Mode ----------

def test_storage_ytm_account_and_mode(tmp_path: Path) -> None:
    store = Storage(tmp_path / "bot.db")
    try:
        assert store.get_mode(USER_ID) == "ym"
        assert store.get_ytm_account(USER_ID) is None
        assert store.ytm_account_count() == 0

        store.set_mode(USER_ID, "ytm")
        assert store.get_mode(USER_ID) == "ytm"
        with pytest.raises(ValueError):
            store.set_mode(USER_ID, "spotify")

        store.set_ytm_account(USER_ID, "browser", {"cookie": "SAPISID=secret123"}, "Andrey")
        assert store.ytm_account_count() == 1
        row = store.get_ytm_account(USER_ID)
        assert row == ("browser", {"cookie": "SAPISID=secret123"}, "Andrey")

        assert store.delete_ytm_account(USER_ID) is True
        assert store.get_ytm_account(USER_ID) is None
    finally:
        store.close()


# ---------- 2. Browser headers & YTM links ----------

def test_parse_browser_headers_formats() -> None:
    curl = (
        "curl 'https://music.youtube.com/youtubei/v1/browse' "
        "-H 'cookie: SID=1; SAPISID=abc/def; HSID=2' "
        "-H 'x-goog-authuser: 1'"
    )
    h1 = parse_browser_headers(curl)
    assert "SAPISID=abc/def" in h1["cookie"]
    assert h1["x-goog-authuser"] == "1"

    raw = "Cookie: __Secure-3PAPISID=xyz\nX-Goog-AuthUser: 0\nUser-Agent: TestUA"
    h2 = parse_browser_headers(raw)
    assert h2["cookie"] == "__Secure-3PAPISID=xyz"
    assert h2["user-agent"] == "TestUA"

    h3 = parse_browser_headers(json.dumps({"cookie": "SAPISID=ok"}))
    assert h3["cookie"] == "SAPISID=ok"

    with pytest.raises(YtmLoginError):
        parse_browser_headers("Cookie: NID=only_no_sapisid")


def test_parse_ytm_link() -> None:
    assert parse_ytm_link("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RD") == parse_ytm_link(
        "https://youtu.be/dQw4w9WgXcQ"
    )
    assert parse_ytm_link("https://music.youtube.com/playlist?list=PL_abc-123").kind == "playlist"
    assert parse_ytm_link("https://music.youtube.com/browse/MPREb_12345").kind == "album"
    assert parse_ytm_link("https://music.youtube.com/channel/UC123456").kind == "artist"
    assert parse_ytm_link("https://music.yandex.ru/track/12345") is None


def test_write_netscape_cookies(tmp_path: Path) -> None:
    p = tmp_path / "cookies.txt"
    _write_netscape_cookies("SAPISID=abc; SID=123", p)
    text = p.read_text(encoding="utf-8")
    assert ".youtube.com\tTRUE\t/\tTRUE\t" in text
    assert "SAPISID\tabc" in text


# ---------- 3. YouTubeMusic client & YtmAccounts ----------

@pytest.mark.asyncio
async def test_ytm_client_operations() -> None:
    raw = FakeYTMusicRaw()
    ytm = YouTubeMusic("browser", {"cookie": "SAPISID=1"}, ytmusic_client=raw)
    assert await ytm.verify() == "Andrey YT"
    assert ytm.can_upload is True

    likes = await ytm.liked_tracks()
    assert len(likes) == 1
    assert likes[0].id == "dQw4w9WgXcQ"
    assert "=w544-h544" in (likes[0].cover_url or "")

    res = await ytm.search("rick")
    assert len(res.tracks) == 1 and len(res.albums) == 1 and len(res.artists) == 1 and len(res.playlists) == 1

    await ytm.like_track("dQw4w9WgXcQ")
    assert raw.rated[-1] == ("dQw4w9WgXcQ", "LIKE")

    pl = await ytm.create_playlist("New List")
    assert pl.title == "New List"
    await ytm.add_to_playlist(pl.id, ["dQw4w9WgXcQ"])
    assert await ytm.upload_song(FAKE_MP3, "test.mp3") == "uploaded"
    await ytm.delete_uploaded_track("ENT_1")
    assert raw.deleted_uploads == ["ENT_1"]

    art, total, art_tracks, art_albums, songs_pl = await ytm.artist_full("UC_daft")
    assert art.name == "Daft Punk"
    assert total == 8 and len(art_tracks) == 8
    assert songs_pl == "VLOLAK5uy_daft"
    assert [a.id for a in art_albums] == ["MPREb_ram", "MPREb_getlucky"]

    # OAuth-аккаунт не может загружать свои треки
    oauth_ytm = YouTubeMusic("oauth", {"access_token": "tok"}, ytmusic_client=raw)
    assert oauth_ytm.can_upload is False
    with pytest.raises(YtmUploadNotSupportedError):
        await oauth_ytm.upload_song(FAKE_MP3, "test.mp3")


@pytest.mark.asyncio
async def test_ytm_accounts_login_and_oauth_unavailable(tmp_path: Path) -> None:
    store = Storage(tmp_path / "bot.db")
    raw = FakeYTMusicRaw()
    ytm_acc = YtmAccounts(store, factory=lambda auth_type, creds: YouTubeMusic(auth_type, creds, ytmusic_client=raw))
    try:
        assert ytm_acc.oauth_available is False
        with pytest.raises(YtmLoginError):
            await ytm_acc.start_oauth_login(USER_ID)

        ytm = await ytm_acc.login_browser(USER_ID, "Cookie: SAPISID=ok")
        assert ytm.account_name == "Andrey YT"
        assert ytm_acc.is_connected(USER_ID) is True
        assert await ytm_acc.logout(USER_ID) is True
        assert ytm_acc.is_connected(USER_ID) is False
    finally:
        await ytm_acc.close()
        store.close()


# ---------- 4. Mini App API в режиме YTM ----------

@pytest.mark.asyncio
async def test_web_ytm_mode_and_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Storage(tmp_path / "bot.db")
    config = Config(bot_token=TOKEN, data_dir=tmp_path)
    bot = Bot(TOKEN)
    accounts = Accounts(store)
    raw = FakeYTMusicRaw()
    ytm_acc = YtmAccounts(store, factory=lambda auth_type, creds: YouTubeMusic(auth_type, creds, ytmusic_client=raw))
    app = create_app(config, bot, accounts, store, sender=None, ytm_accounts=ytm_acc)  # type: ignore[arg-type]

    async with TestClient(TestServer(app)) as client:
        # 1. По умолчанию режим ym
        r = await client.get("/api/me", headers=_headers())
        assert r.status == 200
        me = await r.json()
        assert me["mode"] == "ym"
        assert me["providers"]["ytm"]["connected"] is False

        # 2. Переключаемся на ytm
        r = await client.put("/api/mode", json={"mode": "ytm"}, headers=_headers())
        assert r.status == 200
        assert (await r.json())["mode"] == "ytm"

        # Без входа /api/library возвращает 401 login_required
        r = await client.get("/api/library", headers=_headers())
        assert r.status == 401

        # 3. Вход через браузер
        r = await client.post("/api/ytm/login/browser", json={"headers": "Cookie: SAPISID=ok"}, headers=_headers())
        assert r.status == 200
        data = await r.json()
        assert data["connected"] is True and data["can_upload"] is True

        # 4. /api/me в режиме ytm
        r = await client.get("/api/me", headers=_headers())
        me = await r.json()
        assert me["mode"] == "ytm" and me["connected"] is True and me["can_upload"] is True

        # 5. Библиотека, источник, поиск, лайк, плейлист
        r = await client.get("/api/library", headers=_headers())
        assert r.status == 200
        lib = await r.json()
        assert "dQw4w9WgXcQ" in lib["liked_ids"]
        assert lib["liked_total"] == 4552
        assert any(p["kind"] == "PL_test_1" for p in lib["playlists"])

        r = await client.get("/api/source/pl?ref=PL_test_1", headers=_headers())
        assert r.status == 200
        src = await r.json()
        assert src["tracks"][0]["set_video_id"] == "SET_VID_1"
        assert src["tracks"][0]["stream"].startswith("/media/ytm/stream/")

        r = await client.get("/api/search?q=rick&type=track", headers=_headers())
        assert r.status == 200
        assert len((await r.json())["items"]) == 1

        r = await client.post("/api/likes/dQw4w9WgXcQ", headers=_headers())
        assert r.status == 200

        r = await client.delete(
            "/api/playlists/PL_test_1/tracks/0?track_id=abc12345678&set_video_id=SET_VID_1",
            headers=_headers(),
        )
        assert r.status == 200
        assert raw.removed[-1][0] == "PL_test_1"

        # 6. Загрузка и удаление UGC в YTM + полная страница артиста
        form = FormData()
        form.add_field("file", FAKE_MP3, filename="song.mp3", content_type="audio/mpeg")
        r = await client.post("/api/upload", data=form, headers=_headers())
        assert r.status == 200
        assert (await r.json())["provider"] == "ytm"

        r = await client.delete("/api/ytm/uploads/ENT_1", headers=_headers())
        assert r.status == 200
        assert "ENT_1" in raw.deleted_uploads

        r = await client.get("/api/source/art?ref=UC_daft", headers=_headers())
        assert r.status == 200
        art_data = await r.json()
        assert art_data["total"] == 8 and len(art_data["tracks"]) == 8
        assert len(art_data["albums"]) == 2

        # 6b. Миксы, радио и текст песни (с заглушкой сети LRCLIB -> fallback на YTM)
        r = await client.get("/api/ytm/mixes", headers=_headers())
        assert r.status == 200
        mixes = (await r.json())["mixes"]
        assert len(mixes) == 2 and mixes[0]["id"] == "RDTMAK5uy_super"

        r = await client.post(
            "/api/ytm/radio",
            json={"video_id": "dQw4w9WgXcQ", "exclude": ["rad_2"]},
            headers=_headers(),
        )
        assert r.status == 200
        rad = await r.json()
        assert rad["playlist_id"] == "RDAMVMdQw4w9WgXcQ"
        assert [t["id"] for t in rad["tracks"]] == ["rad_1"]
        assert rad["tracks"][0]["duration"] == 225

        monkeypatch.setattr("bot.lyrics._lrclib_json", lambda *_a, **_kw: asyncio_none())
        r = await client.get("/api/lyrics?title=Never&artist=Rick&provider=ytm&id=dQw4w9WgXcQ", headers=_headers())
        assert r.status == 200
        lyr = await r.json()
        assert lyr["synced"] is False and "Never gonna give you up" in lyr["plain"] and lyr["source"] == "TestYTM"

        # 7. Выход из YTM
        r = await client.post("/api/ytm/logout", headers=_headers())
        assert r.status == 200
        assert ytm_acc.is_connected(USER_ID) is False

    await bot.session.close()
    await ytm_acc.close()
    store.close()


async def asyncio_none() -> None:
    return None


def test_parse_lrc_and_mixes() -> None:
    lines = parse_lrc("[ar:Rick]\n[00:10.50]Line one\n[01:02.250][00:02]Chorus")
    assert lines == [
        {"t": 2.0, "text": "Chorus"},
        {"t": 10.5, "text": "Line one"},
        {"t": 62.25, "text": "Chorus"},
    ]
    assert parse_lrc("") == []


@pytest.mark.asyncio
async def test_ytm_mixes_radio_and_lyrics() -> None:
    ytm = YouTubeMusic("browser", {"Cookie": "SAPISID=ok"}, ytmusic_client=FakeYTMusicRaw())
    mixes = await ytm.home_mixes()
    assert [m["id"] for m in mixes] == ["RDTMAK5uy_super", "PL_mix_extra"]

    pl_id, tracks, lyr_id = await ytm.radio_tracks(video_id="dQw4w9WgXcQ")
    assert pl_id == "RDAMVMdQw4w9WgXcQ" and lyr_id == "MPLYt_test"
    assert len(tracks) == 2 and tracks[0].duration_ms == 225000
    assert tracks[0].cover_url and "lh3.googleusercontent.com" in tracks[0].cover_url

    plain = await ytm.get_plain_lyrics("dQw4w9WgXcQ")
    assert plain is not None and plain[1] == "TestYTM"


@pytest.mark.asyncio
async def test_ytm_bot_router_guards_and_fast_chat_download(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from aiogram.types import Update

    from bot.callbacks import MenuCb, TrackCb
    from bot.main import build_dispatcher
    from bot.ytm import YtmTrack

    store = Storage(tmp_path / "bot.db")
    config = Config(bot_token=TOKEN, data_dir=tmp_path)
    bot = Bot(TOKEN)
    sent_texts: list[str] = []
    cb_answers: list[str] = []

    async def fake_call(_bot: Any, method: Any, *_args: Any, **_kwargs: Any) -> Any:
        name = type(method).__name__
        if name == "SendMessage":
            sent_texts.append(method.text)
            return AsyncMock()
        if name == "AnswerCallbackQuery":
            cb_answers.append(method.text or "")
            return True
        return AsyncMock()

    bot.session.make_request = AsyncMock(side_effect=fake_call)  # type: ignore[method-assign]
    accounts = Accounts(store)
    raw = FakeYTMusicRaw()
    ytm_acc = YtmAccounts(store, factory=lambda auth_type, creds: YouTubeMusic(auth_type, creds, ytmusic_client=raw))
    store.set_mode(USER_ID, "ytm")
    store.set_ytm_account(USER_ID, "browser", {"cookie": "SAPISID=ok"}, "Andrey YT")
    dp = build_dispatcher(config, bot, accounts, store, ytm_accounts=ytm_acc)
    try:
        user_json = {"id": USER_ID, "is_bot": False, "first_name": "Andrey"}
        chat_json = {"id": USER_ID, "type": "private"}

        # 1. Текстовый поиск в YTM не падает в browse.on_text (раньше код c65ffd)
        upd_text = Update.model_validate({
            "update_id": 1,
            "message": {"message_id": 10, "date": 1700000000, "chat": chat_json, "from": user_json, "text": "rick"},
        })
        await dp.feed_update(bot, upd_text)
        assert any("Поиск: rick" in t for t in sent_texts)

        # 2. Нажатие «Настройки/Аккаунт» в YTM не падает в account.on_account (раньше 5d8d21/374b11)
        upd_acc = Update.model_validate({
            "update_id": 2,
            "callback_query": {
                "id": "cb1",
                "from": user_json,
                "chat_instance": "ci1",
                "data": MenuCb(action="account").pack(),
                "message": {"message_id": 11, "date": 1700000000, "chat": chat_json, "text": "m"},
            },
        })
        await dp.feed_update(bot, upd_acc)
        assert any("YouTube Music" in t for t in sent_texts)

        # 3. Нажатие «Мне нравится» в YTM не падает в common.menu_likes (раньше fc08e7)
        upd_likes = Update.model_validate({
            "update_id": 3,
            "callback_query": {
                "id": "cb2",
                "from": user_json,
                "chat_instance": "ci1",
                "data": MenuCb(action="likes").pack(),
                "message": {"message_id": 12, "date": 1700000000, "chat": chat_json, "text": "m"},
            },
        })
        await dp.feed_update(bot, upd_likes)
        assert any("Мне нравится" in t for t in sent_texts)

        # 4. Старая Яндексовая кнопка трека в режиме YTM мягко уходит в stale, а не падает
        upd_old = Update.model_validate({
            "update_id": 4,
            "callback_query": {
                "id": "cb3",
                "from": user_json,
                "chat_instance": "ci1",
                "data": TrackCb(action="dl", track="12345").pack(),
                "message": {"message_id": 13, "date": 1700000000, "chat": chat_json, "text": "m"},
            },
        })
        await dp.feed_update(bot, upd_old)
        assert any("устарела" in a.lower() for a in cb_answers)

        # 5. download_fast_for_chat возвращает .m4a при mp4-потоке без перекодирования
        ytm = await ytm_acc.get(USER_ID)
        assert ytm is not None
        ytm._download_raw_audio = AsyncMock(  # type: ignore[method-assign]
            return_value=(b"\x00\x00\x00\x18ftypM4A ", ".m4a", "audio/mp4"),
        )
        ytm._fetch_cover = AsyncMock(return_value=None)  # type: ignore[method-assign]
        tr = YtmTrack(id="v1", title="Song", artists=("Artist",))
        data, ext, _ = await ytm.download_fast_for_chat(tr, 320)
        assert ext == ".m4a" and data.startswith(b"\x00\x00\x00\x18ftyp")
    finally:
        # Освобождаем глобальные синглтоны-роутеры для следующих тестов (test_bot_flow)
        for root_r in dp.sub_routers:
            for sub in root_r.sub_routers:
                sub._parent_router = None
        await ytm_acc.close()
        await bot.session.close()
        store.close()
