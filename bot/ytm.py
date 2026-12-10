"""Обёртка над YouTube Music: ytmusicapi (метаданные, библиотека, UGC) + yt-dlp (стриминг и скачивание)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import aiohttp
import requests

from bot.audio import convert_to_mp3, ffmpeg_available, remux_and_tag_m4a, safe_filename, tag_mp3

log = logging.getLogger(__name__)

YTM_STREAM_TTL = 1800  # сек: прямые ссылки YouTube живут ~4–6 часов, кэшируем на 30 мин
YTM_MAX_CONCURRENT = 6
YTM_UNREACHABLE = (
    "Сервер бота сейчас не может связаться с YouTube Music — он не отвечает. "
    "Обычно это временно; попробуйте через минуту."
)
YTM_UPLOAD_BROWSER_ONLY = (
    "Загрузка своих треков в YouTube Music работает только при входе через браузер (cookie). "
    "Переподключите YouTube Music способом «Через браузер»."
)

_DURATION_RE = re.compile(r"^(?:(\d+):)?(\d+):(\d+)$")
_COOKIE_DOMAINS = (".youtube.com", ".music.youtube.com", ".google.com")


class YtmError(RuntimeError):
    """Базовая ошибка работы с YouTube Music."""


class YtmNotReady(YtmError):
    """Не удалось подготовить клиент YouTube Music."""

    def __init__(self, message: str, *, network: bool = False, busy: bool = False) -> None:
        super().__init__(message)
        self.network = network
        self.busy = busy


class YtmAuthError(YtmError):
    """Вход в YouTube Music устарел или отклонён."""


class YtmUploadNotSupportedError(YtmError):
    """Загрузка своих треков недоступна при текущем типе входа (OAuth)."""


class YtmUnavailableError(YtmError):
    """Трек недоступен для воспроизведения или скачивания."""


@dataclass(frozen=True)
class YtmTrack:
    id: str
    title: str
    artists: tuple[str, ...] = ()
    artist_id: str | None = None
    album: str | None = None
    album_id: str | None = None
    duration_ms: int = 0
    cover_url: str | None = None
    available: bool = True
    set_video_id: str | None = None
    is_upload: bool = False
    entity_id: str | None = None
    like_status: str | None = None  # LIKE | DISLIKE | INDIFFERENT

    @property
    def artists_text(self) -> str:
        return ", ".join(self.artists) if self.artists else "Неизвестный исполнитель"

    @property
    def filename(self) -> str:
        name = f"{self.artists_text} - {self.title}" if self.artists else self.title
        return safe_filename(name) + ".mp3"


@dataclass(frozen=True)
class YtmPlaylist:
    id: str
    title: str
    count: int | None = None
    cover_url: str | None = None
    owner: str | None = None
    is_uploads: bool = False


@dataclass(frozen=True)
class YtmAlbum:
    id: str
    title: str
    artists: str = ""
    year: int | None = None
    cover_url: str | None = None


@dataclass(frozen=True)
class YtmArtist:
    id: str
    name: str
    cover_url: str | None = None


@dataclass(frozen=True)
class YtmSearchResult:
    tracks: list[YtmTrack] = field(default_factory=list)
    albums: list[YtmAlbum] = field(default_factory=list)
    artists: list[YtmArtist] = field(default_factory=list)
    playlists: list[YtmPlaylist] = field(default_factory=list)


# ---------- парсинг ответов ytmusicapi ----------

def _best_thumb(thumbnails: list[dict[str, Any]] | None) -> str | None:
    if not thumbnails:
        return None
    best = max(thumbnails, key=lambda t: (int(t.get("width") or 0) * int(t.get("height") or 0)))
    url = best.get("url")
    if not isinstance(url, str) or not url:
        return None
    # Для квадратных обложек lh3.googleusercontent.com можно запросить нормальный размер
    return re.sub(r"=w\d+-h\d+", "=w544-h544", url)


def _parse_duration_ms(item: dict[str, Any]) -> int:
    sec = item.get("duration_seconds")
    if isinstance(sec, (int, float)) and sec > 0:
        return int(sec * 1000)
    length_sec = item.get("lengthSeconds")
    if isinstance(length_sec, (int, float, str)) and str(length_sec).isdigit():
        return int(length_sec) * 1000
    text = item.get("duration") or item.get("length")
    if isinstance(text, str):
        m = _DURATION_RE.match(text.strip())
        if m:
            h, mins, s = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
            return (h * 3600 + mins * 60 + s) * 1000
    return 0


def _clean_playlist_id(playlist_id: str) -> str:
    pid = playlist_id.strip()
    if pid.startswith("VL") and len(pid) > 2:
        return pid[2:]
    return pid


def _parse_track(item: dict[str, Any], *, is_upload: bool = False) -> YtmTrack | None:
    video_id = item.get("videoId")
    if not video_id or not isinstance(video_id, str):
        return None
    raw_artists = item.get("artists") or item.get("artist") or []
    artists: list[str] = []
    artist_id: str | None = None
    if isinstance(raw_artists, list):
        for a in raw_artists:
            if isinstance(a, dict) and a.get("name"):
                artists.append(str(a["name"]))
                if artist_id is None and a.get("id"):
                    artist_id = str(a["id"])
            elif isinstance(a, str) and a:
                artists.append(a)
    elif isinstance(raw_artists, str) and raw_artists:
        artists.append(raw_artists)

    raw_album = item.get("album")
    album_title: str | None = None
    album_id: str | None = None
    if isinstance(raw_album, dict):
        album_title = raw_album.get("name") or None
        album_id = raw_album.get("id") or None
    elif isinstance(raw_album, str) and raw_album:
        album_title = raw_album

    thumbs = item.get("thumbnails")
    if not thumbs and isinstance(item.get("thumbnail"), dict):
        thumbs = item["thumbnail"].get("thumbnails")
    elif not thumbs and isinstance(item.get("thumbnail"), list):
        thumbs = item["thumbnail"]

    available = item.get("isAvailable", True) is not False
    return YtmTrack(
        id=video_id,
        title=str(item.get("title") or "Без названия"),
        artists=tuple(artists),
        artist_id=artist_id,
        album=album_title,
        album_id=album_id,
        duration_ms=_parse_duration_ms(item),
        cover_url=_best_thumb(thumbs),
        available=available,
        set_video_id=item.get("setVideoId") or None,
        is_upload=is_upload or bool(item.get("entityId")),
        entity_id=item.get("entityId") or None,
        like_status=item.get("likeStatus") or None,
    )


def _parse_playlist(item: dict[str, Any]) -> YtmPlaylist | None:
    pid = item.get("playlistId") or item.get("browseId")
    if not pid or not isinstance(pid, str):
        return None
    pid = _clean_playlist_id(pid)
    raw_count = item.get("count")
    if raw_count is None:
        raw_count = item.get("itemCount")
    count: int | None = None
    if isinstance(raw_count, int):
        count = raw_count
    elif isinstance(raw_count, str):
        digits = re.sub(r"\D", "", raw_count)
        count = int(digits) if digits else None

    owner = None
    author = item.get("author")
    if isinstance(author, list) and author:
        first = author[0]
        owner = first.get("name") if isinstance(first, dict) else str(first)
    elif isinstance(author, dict):
        owner = author.get("name")
    elif isinstance(author, str):
        owner = author

    return YtmPlaylist(
        id=pid,
        title=str(item.get("title") or "Без названия"),
        count=count,
        cover_url=_best_thumb(item.get("thumbnails")),
        owner=owner,
    )


def _parse_album(item: dict[str, Any]) -> YtmAlbum | None:
    bid = item.get("browseId")
    if not bid or not isinstance(bid, str):
        return None
    raw_artists = item.get("artists") or []
    artists = ", ".join(a.get("name", "") for a in raw_artists if isinstance(a, dict) and a.get("name"))
    raw_year = item.get("year")
    year = int(raw_year) if isinstance(raw_year, int) or (isinstance(raw_year, str) and raw_year.isdigit()) else None
    return YtmAlbum(
        id=bid,
        title=str(item.get("title") or "Без названия"),
        artists=artists,
        year=year,
        cover_url=_best_thumb(item.get("thumbnails")),
    )


def _parse_artist(item: dict[str, Any]) -> YtmArtist | None:
    bid = item.get("browseId")
    name = item.get("artist") or item.get("title")
    if not bid or not isinstance(bid, str) or not name:
        return None
    return YtmArtist(id=bid, name=str(name), cover_url=_best_thumb(item.get("thumbnails")))


def _write_netscape_cookies(cookie_header: str, path: Path) -> None:
    """Конвертирует HTTP-заголовок Cookie в Netscape cookies.txt для yt-dlp."""
    lines = ["# Netscape HTTP Cookie File"]
    expiry = str(int(time.time()) + 86400 * 365)
    for part in cookie_header.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if not name:
            continue
        for domain in _COOKIE_DOMAINS:
            lines.append(f"{domain}\tTRUE\t/\tTRUE\t{expiry}\t{name}\t{value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _is_auth_exception(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(
        tok in text
        for tok in (
            "401",
            "403",
            "unauthorized",
            "unauthenticated",
            "sign in",
            "login_required",
            "activeaccountheaderrenderer",
            "cookie",
        )
    )


def _is_network_exception(exc: BaseException) -> bool:
    return isinstance(exc, (requests.RequestException, aiohttp.ClientError, TimeoutError, OSError))


class _PersistentJsSolver:
    """Долгоживущий Deno-процесс для мгновенного решения YouTube N/SIG с кэшем preprocessed player.js в V8."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._loaded_urls: set[str] = set()
        self._script_path: str | None = None

    def _ensure_script(self) -> str | None:
        if self._script_path and Path(self._script_path).exists():
            return self._script_path
        if not shutil.which("deno"):
            return None
        try:
            import yt_dlp_ejs.yt.solver
            lib_code = yt_dlp_ejs.yt.solver.lib()
            core_code = yt_dlp_ejs.yt.solver.core()
        except Exception:
            return None
        code = (
            f"{lib_code}\n"
            "function require(name) {\n"
            "  const res = (lib?.lib ?? lib)[name];\n"
            "  if (!res) throw 'Missing lib: ' + name;\n"
            "  return res;\n"
            "}\n"
            "if (typeof structuredClone !== 'function') {\n"
            "  function structuredClone(x) { return JSON.parse(JSON.stringify(x)); }\n"
            "}\n"
            f"{core_code}\n"
            "const cached = new Map();\n"
            "const dec = new TextDecoder();\n"
            "const enc = new TextEncoder();\n"
            "let buf = '';\n"
            "for await (const chunk of Deno.stdin.readable) {\n"
            "  buf += dec.decode(chunk, { stream: true });\n"
            "  let nl;\n"
            "  while ((nl = buf.indexOf('\\n')) >= 0) {\n"
            "    const line = buf.slice(0, nl).trim();\n"
            "    buf = buf.slice(nl + 1);\n"
            "    if (!line) continue;\n"
            "    try {\n"
            "      const msg = JSON.parse(line);\n"
            "      let pre = cached.get(msg.player_url);\n"
            "      const payload = pre\n"
            "        ? { type: 'preprocessed', preprocessed_player: pre, requests: msg.requests }\n"
            "        : { type: 'player', player: msg.player, requests: msg.requests, output_preprocessed: true };\n"
            "      const out = jsc.default(payload);\n"
            "      if (!pre && out.preprocessed_player) {\n"
            "        if (cached.size >= 4) cached.clear();\n"
            "        cached.set(msg.player_url, out.preprocessed_player);\n"
            "        delete out.preprocessed_player;\n"
            "      }\n"
            "      await Deno.stdout.write(enc.encode(JSON.stringify(out) + '\\n'));\n"
            "    } catch (e) {\n"
            "      await Deno.stdout.write(enc.encode(JSON.stringify({ type: 'error', error: String(e) }) + '\\n'));\n"
            "    }\n"
            "  }\n"
            "}\n"
        )
        fd, path = tempfile.mkstemp(prefix="yt_solver_", suffix=".mjs")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(code)
        self._script_path = path
        return path

    def _reset(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
                self._proc.wait(timeout=1)
            except Exception:
                pass
            self._proc = None
        self._loaded_urls.clear()

    def _query(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        script = self._ensure_script()
        if not script:
            return None
        if self._proc is None or self._proc.poll() is not None:
            self._reset()
            self._proc = subprocess.Popen(
                ["deno", "run", "--no-prompt", "--no-remote", "--no-npm", script],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
            )
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self._proc.stdin.flush()
        raw_line = self._proc.stdout.readline()
        if not raw_line:
            self._reset()
            return None
        return json.loads(raw_line)

    def solve_challenges(
        self,
        player_url: str,
        get_player_js: Any,
        n_values: list[str],
        s_values: list[str],
    ) -> tuple[dict[str, str], dict[str, str]] | None:
        if not n_values and not s_values:
            return {}, {}
        reqs: list[dict[str, Any]] = []
        if n_values:
            reqs.append({"type": "n", "challenges": list(dict.fromkeys(n_values))})
        if s_values:
            reqs.append({"type": "sig", "challenges": list(dict.fromkeys(s_values))})
        with self._lock:
            for attempt in range(2):
                payload: dict[str, Any] = {"player_url": player_url, "requests": reqs}
                if player_url not in self._loaded_urls or attempt > 0:
                    code = get_player_js()
                    if not code:
                        return None
                    payload["player"] = code
                try:
                    out = self._query(payload)
                except Exception as e:
                    log.debug("Persistent deno solver error: %s", e)
                    self._reset()
                    continue
                if not isinstance(out, dict) or out.get("type") == "error":
                    self._reset()
                    continue
                self._loaded_urls.add(player_url)
                n_map: dict[str, str] = {}
                s_map: dict[str, str] = {}
                for req, resp in zip(reqs, out.get("responses") or [], strict=False):
                    if resp.get("type") != "result" or not isinstance(resp.get("data"), dict):
                        continue
                    target = n_map if req["type"] == "n" else s_map
                    for k, v in resp["data"].items():
                        if isinstance(v, str) and v:
                            target[k] = v
                return n_map, s_map
        return None


_js_solver = _PersistentJsSolver()


class YouTubeMusic:
    """Асинхронная обёртка над ytmusicapi + yt-dlp для одного пользователя."""

    def __init__(
        self,
        auth_type: str,
        credentials: dict[str, Any],
        *,
        oauth_client_id: str | None = None,
        oauth_client_secret: str | None = None,
        proxy: str | None = None,
        pot_url: str | None = None,
        max_bitrate: int = 320,
        ytmusic_client: Any | None = None,
    ) -> None:
        self.auth_type = auth_type  # "oauth" | "browser"
        self._credentials = dict(credentials)
        self._oauth_client_id = oauth_client_id
        self._oauth_client_secret = oauth_client_secret
        self._proxy = proxy
        self._pot_url = pot_url.rstrip("/") if pot_url else None
        self.max_bitrate = max_bitrate
        self._client = ytmusic_client
        self._sem = asyncio.Semaphore(YTM_MAX_CONCURRENT)
        self._stream_cache: dict[tuple[str, int], tuple[float, str, str, dict[str, str]]] = {}
        self._pot_cache: dict[str, tuple[float, str]] = {}
        self._player_js_cache: tuple[float, str, int | None, str | None] | None = None
        self._track_cache: dict[str, YtmTrack] = {}
        self._cover_cache: dict[str, bytes] = {}
        self._http: aiohttp.ClientSession | None = None
        self.account_name: str | None = None

    def _get_http(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            connector = aiohttp.TCPConnector(family=socket.AF_INET, limit=24)
            self._http = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(total=120, sock_read=30),
            )
        return self._http

    async def close(self) -> None:
        if self._http is not None and not self._http.closed:
            await self._http.close()
        self._http = None

    def _remember_tracks(self, tracks: list[YtmTrack]) -> list[YtmTrack]:
        if len(self._track_cache) > 2000:
            self._track_cache.clear()
        for t in tracks:
            self._track_cache[t.id] = t
        return tracks

    @property
    def can_upload(self) -> bool:
        """Загрузка своих треков (UGC) в ytmusicapi поддерживается только с browser-авторизацией."""
        return self.auth_type == "browser"

    def _cookie_header(self) -> str | None:
        if self.auth_type != "browser":
            return None
        for key, value in self._credentials.items():
            if key.lower() == "cookie" and isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _build_client(self) -> Any:
        from ytmusicapi import OAuthCredentials, YTMusic

        session = requests.Session()
        if self._proxy:
            session.proxies = {"http": self._proxy, "https": self._proxy}

        if self.auth_type == "oauth":
            if not self._oauth_client_id or not self._oauth_client_secret:
                raise YtmNotReady("OAuth YouTube Music не настроен на сервере (нет YTM_CLIENT_ID/YTM_CLIENT_SECRET)")
            oauth_creds = OAuthCredentials(
                client_id=self._oauth_client_id,
                client_secret=self._oauth_client_secret,
                session=session,
            )
            return YTMusic(auth=dict(self._credentials), oauth_credentials=oauth_creds, requests_session=session)
        return YTMusic(auth=dict(self._credentials), requests_session=session)

    def _ensure_client(self) -> Any:
        if self._client is None:
            self._client = self._build_client()
        return self._client

    async def _call(self, fn_name: str, *args: Any, **kwargs: Any) -> Any:
        async with self._sem:
            client = self._ensure_client()
            method = getattr(client, fn_name)
            try:
                return await asyncio.to_thread(method, *args, **kwargs)
            except Exception as e:
                if _is_auth_exception(e):
                    raise YtmAuthError("YouTube Music отклонил вход — подключите аккаунт заново") from e
                if _is_network_exception(e):
                    raise YtmNotReady(YTM_UNREACHABLE, network=True) from e
                raise YtmError(f"Ошибка YouTube Music: {e}") from e

    async def verify(self) -> str | None:
        """Проверяет живой доступ и возвращает имя аккаунта (если удалось прочитать)."""
        try:
            info = await self._call("get_account_info")
            if isinstance(info, dict):
                name = info.get("accountName") or info.get("channelHandle")
                if name:
                    self.account_name = str(name)
                    return self.account_name
        except YtmAuthError:
            raise
        except YtmError:
            # У некоторых аккаунтов get_account_info может быть пуст — проверяем через get_library_playlists
            await self._call("get_library_playlists", limit=1)
        return self.account_name

    # ---------- библиотека, поиск, плейлисты ----------

    async def liked_tracks_info(self, limit: int | None = 100) -> tuple[int, list[YtmTrack]]:
        """Возвращает (настоящее общее число лайков из trackCount, загруженные треки)."""
        data = await self._call("get_liked_songs", limit=limit) or {}
        tracks = self._remember_tracks(
            [t for item in (data.get("tracks") or []) if (t := _parse_track(item)) is not None]
        )
        raw_total = data.get("trackCount")
        total = int(raw_total) if isinstance(raw_total, int) and raw_total > 0 else len(tracks)
        return max(total, len(tracks)), self._remember_tracks(tracks)

    async def liked_tracks(self, limit: int | None = 200) -> list[YtmTrack]:
        _, tracks = await self.liked_tracks_info(limit=limit)
        return tracks

    async def liked_ids(self, limit: int | None = 200) -> set[str]:
        return {t.id for t in await self.liked_tracks(limit=limit)}

    async def playlists(self, limit: int = 100) -> list[YtmPlaylist]:
        items = await self._call("get_library_playlists", limit=limit) or []
        result: list[YtmPlaylist] = []
        for item in items:
            pl = _parse_playlist(item)
            if pl is not None and pl.id != "LM":  # LM — это «Мне нравится», показываем отдельно
                result.append(pl)
        return result

    async def uploaded_tracks(self, limit: int | None = 500) -> list[YtmTrack]:
        if not self.can_upload:
            return []
        try:
            items = await self._call("get_library_upload_songs", limit=limit) or []
        except YtmError as e:
            log.debug("Не удалось получить загруженные треки YTM: %s", e)
            return []
        return self._remember_tracks([t for item in items if (t := _parse_track(item, is_upload=True)) is not None])

    async def playlist_tracks(self, playlist_id: str, limit: int | None = 500) -> tuple[YtmPlaylist, list[YtmTrack]]:
        pid = _clean_playlist_id(playlist_id)
        if pid == "LM":
            total, tracks = await self.liked_tracks_info(limit=limit)
            return YtmPlaylist(id="LM", title="Мне нравится", count=total), tracks
        if pid == "UPLOADS":
            tracks = await self.uploaded_tracks(limit=limit)
            return YtmPlaylist(id="UPLOADS", title="Загруженные треки", count=len(tracks), is_uploads=True), tracks
        data: dict[str, Any] = {}
        try:
            data = await self._call("get_playlist", pid, limit=limit) or {}
        except YtmError:
            if not pid.startswith("RD"):
                raise
        if pid.startswith("RD") and not data.get("tracks"):
            watch = await self._call("get_watch_playlist", playlistId=pid, limit=limit or 50) or {}
            if isinstance(watch, dict) and watch.get("tracks"):
                data = watch
        tracks = self._remember_tracks(
            [t for item in (data.get("tracks") or []) if (t := _parse_track(item)) is not None]
        )
        author = data.get("author")
        owner = author.get("name") if isinstance(author, dict) else (str(author) if author else None)
        raw_total = data.get("trackCount")
        total = int(raw_total) if isinstance(raw_total, int) and raw_total > 0 else len(tracks)
        pl = YtmPlaylist(
            id=pid,
            title=str(data.get("title") or "Плейлист"),
            count=max(total, len(tracks)),
            cover_url=_best_thumb(data.get("thumbnails")),
            owner=owner,
        )
        return pl, self._remember_tracks(tracks)

    async def album_tracks(self, browse_id: str) -> tuple[YtmAlbum, list[YtmTrack]]:
        if not browse_id.startswith("MPREb_"):
            pl, tracks = await self.playlist_tracks(browse_id, limit=None)
            album = YtmAlbum(id=browse_id, title=pl.title, artists=pl.owner or "", cover_url=pl.cover_url)
            return album, tracks

        data = await self._call("get_album", browse_id) or {}
        cover = _best_thumb(data.get("thumbnails"))
        artists = ", ".join(
            a.get("name", "") for a in (data.get("artists") or []) if isinstance(a, dict) and a.get("name")
        )
        raw_year = data.get("year")
        is_year = isinstance(raw_year, int) or (isinstance(raw_year, str) and raw_year.isdigit())
        year = int(raw_year) if is_year else None
        album = YtmAlbum(
            id=browse_id, title=str(data.get("title") or "Альбом"), artists=artists, year=year, cover_url=cover,
        )
        tracks: list[YtmTrack] = []
        for item in data.get("tracks") or []:
            t = _parse_track(item)
            if t is None:
                continue
            updates: dict[str, Any] = {}
            if not t.cover_url and cover:
                updates["cover_url"] = cover
            if not t.album:
                updates["album"] = album.title
            if not t.album_id:
                updates["album_id"] = browse_id
            if not t.artists and artists:
                updates["artists"] = tuple(a.strip() for a in artists.split(",") if a.strip())
            if updates:
                t = YtmTrack(**{**t.__dict__, **updates})
            tracks.append(t)
        return album, self._remember_tracks(tracks)

    async def artist_full(
        self, channel_id: str, limit: int | None = 100,
    ) -> tuple[YtmArtist, int, list[YtmTrack], list[YtmAlbum], str | None]:
        """Возвращает (артист, всего_треков, треки, альбомы_и_синглы, playlist_id_всех_треков)."""
        data = await self._call("get_artist", channel_id) or {}
        artist = YtmArtist(
            id=channel_id,
            name=str(data.get("name") or "Исполнитель"),
            cover_url=_best_thumb(data.get("thumbnails")),
        )
        songs_block = data.get("songs") or {}
        songs_pl_id = songs_block.get("browseId") or None
        tracks: list[YtmTrack] = []
        total = 0

        if isinstance(songs_pl_id, str) and songs_pl_id:
            try:
                pl, tracks = await self.playlist_tracks(songs_pl_id, limit=limit)
                total = pl.count or len(tracks)
            except YtmError as e:
                log.debug("Не удалось загрузить полный плейлист артиста %s: %s", channel_id, e)
                songs_pl_id = None

        if not tracks:
            results = songs_block.get("results") or []
            tracks = [t for item in results if (t := _parse_track(item)) is not None]
            total = len(tracks)

        albums: list[YtmAlbum] = []
        seen_alb: set[str] = set()
        for section_key in ("albums", "singles"):
            sec = data.get(section_key) or {}
            for item in sec.get("results") or []:
                alb = _parse_album(item)
                if alb is not None and alb.id not in seen_alb:
                    seen_alb.add(alb.id)
                    if not alb.artists:
                        alb = YtmAlbum(
                            id=alb.id, title=alb.title, artists=artist.name, year=alb.year, cover_url=alb.cover_url,
                        )
                    albums.append(alb)

        return artist, max(total, len(tracks)), tracks, albums, songs_pl_id

    async def artist_tracks(self, channel_id: str, limit: int | None = 100) -> tuple[YtmArtist, list[YtmTrack]]:
        artist, _, tracks, _, _ = await self.artist_full(channel_id, limit=limit)
        return artist, tracks

    async def get_track(self, video_id: str) -> YtmTrack | None:
        if cached := self._track_cache.get(video_id):
            return cached
        data = await self._call("get_song", video_id)
        if not isinstance(data, dict):
            return None
        details = data.get("videoDetails") or {}
        if not details.get("videoId"):
            return None
        thumbs = (details.get("thumbnail") or {}).get("thumbnails")
        author = details.get("author")
        tr = YtmTrack(
            id=str(details["videoId"]),
            title=str(details.get("title") or "Без названия"),
            artists=(str(author),) if author else (),
            duration_ms=_parse_duration_ms(details),
            cover_url=_best_thumb(thumbs),
            available=(data.get("playabilityStatus") or {}).get("status", "OK") == "OK",
        )
        self._remember_tracks([tr])
        return tr

    async def search_kind(self, query: str, kind: str = "track", limit: int = 25) -> list[Any]:
        """Быстрый поиск только одного типа (1 запрос к YouTube вместо 4)."""
        q = query.strip()
        if not q:
            return []
        yt_filter = {
            "track": "songs",
            "album": "albums",
            "artist": "artists",
            "playlist": "community_playlists",
        }.get(kind, "songs")
        raw = await self._call("search", q, filter=yt_filter, limit=limit)
        items = raw if isinstance(raw, list) else []
        if kind == "track":
            return self._remember_tracks([t for item in items if (t := _parse_track(item)) is not None])
        if kind == "album":
            return [a for item in items if (a := _parse_album(item)) is not None]
        if kind == "artist":
            return [a for item in items if (a := _parse_artist(item)) is not None]
        return [p for item in items if (p := _parse_playlist(item)) is not None]

    async def search(self, query: str, limit: int = 20) -> YtmSearchResult:
        q = query.strip()
        if not q:
            return YtmSearchResult()
        songs_raw, albums_raw, artists_raw, playlists_raw = await asyncio.gather(
            self._call("search", q, filter="songs", limit=limit),
            self._call("search", q, filter="albums", limit=min(limit, 8)),
            self._call("search", q, filter="artists", limit=min(limit, 8)),
            self._call("search", q, filter="community_playlists", limit=min(limit, 8)),
            return_exceptions=True,
        )
        # Если все четыре упали — пробросим первую ошибку
        if all(isinstance(x, BaseException) for x in (songs_raw, albums_raw, artists_raw, playlists_raw)):
            raise songs_raw  # type: ignore[misc]

        songs_list = songs_raw if isinstance(songs_raw, list) else []
        albums_list = albums_raw if isinstance(albums_raw, list) else []
        artists_list = artists_raw if isinstance(artists_raw, list) else []
        playlists_list = playlists_raw if isinstance(playlists_raw, list) else []
        tracks = self._remember_tracks([t for item in songs_list if (t := _parse_track(item)) is not None])
        albums = [a for item in albums_list if (a := _parse_album(item)) is not None]
        artists = [a for item in artists_list if (a := _parse_artist(item)) is not None]
        playlists = [p for item in playlists_list if (p := _parse_playlist(item)) is not None]
        return YtmSearchResult(tracks=tracks, albums=albums, artists=artists, playlists=playlists)

    async def home_mixes(self, limit: int = 4) -> list[dict[str, Any]]:
        """Персональные миксы и подборки с главной YouTube Music."""
        raw = await self._call("get_home", limit=limit)
        sections = raw if isinstance(raw, list) else []
        seen: set[str] = set()
        mixes: list[tuple[int, dict[str, Any]]] = []
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            sec_title = str(sec.get("title") or "").strip()
            for item in sec.get("contents") or []:
                if not isinstance(item, dict):
                    continue
                raw_pid = item.get("playlistId") or item.get("browseId")
                if not isinstance(raw_pid, str) or not raw_pid:
                    continue
                pid = _clean_playlist_id(raw_pid)
                if pid in ("LM", "UPLOADS") or pid.startswith("RDAMVM") or pid in seen:
                    continue
                # Альбомы (MPREb_) и каналы артистов (UC...) — не миксы
                if not item.get("playlistId") and not pid.startswith(("RD", "PL", "OLAK")):
                    continue
                seen.add(pid)
                prio = 0 if pid.startswith(("RDTMAK", "RDCLAK", "RDPN")) else 1
                mixes.append((
                    prio,
                    {
                        "id": pid,
                        "title": str(item.get("title") or "Микс"),
                        "subtitle": str(item.get("description") or sec_title or "Подборка YouTube Music"),
                        "cover": _best_thumb(item.get("thumbnails")),
                        "section": sec_title,
                    },
                ))
        mixes.sort(key=lambda pair: pair[0])
        return [item for _, item in mixes[:20]]

    async def radio_tracks(
        self,
        *,
        video_id: str | None = None,
        playlist_id: str | None = None,
        limit: int = 25,
    ) -> tuple[str | None, list[YtmTrack], str | None]:
        """Бесконечное радио по треку или треки микса YTM (get_watch_playlist)."""
        kwargs: dict[str, Any] = {"limit": limit}
        if video_id:
            kwargs["videoId"] = video_id
            kwargs["radio"] = True
        elif playlist_id:
            kwargs["playlistId"] = _clean_playlist_id(playlist_id)
        else:
            return None, [], None
        data = await self._call("get_watch_playlist", **kwargs) or {}
        if not isinstance(data, dict):
            return None, [], None
        tracks = self._remember_tracks(
            [t for item in (data.get("tracks") or []) if (t := _parse_track(item)) is not None]
        )
        raw_pl = data.get("playlistId")
        out_pl = str(raw_pl) if isinstance(raw_pl, str) and raw_pl else None
        raw_lyr = data.get("lyrics")
        lyrics_id = str(raw_lyr) if isinstance(raw_lyr, str) and raw_lyr else None
        return out_pl, tracks, lyrics_id

    async def get_plain_lyrics(self, video_id: str) -> tuple[str, str | None] | None:
        """Обычный текст песни из YouTube Music (запасной вариант, когда нет LRC)."""
        try:
            watch = await self._call("get_watch_playlist", videoId=video_id, limit=5) or {}
        except YtmError:
            return None
        if not isinstance(watch, dict):
            return None
        bid = watch.get("lyrics")
        if not isinstance(bid, str) or not bid:
            return None
        try:
            data = await self._call("get_lyrics", bid, timestamps=False) or {}
        except YtmError:
            return None
        if not isinstance(data, dict):
            return None
        text = str(data.get("lyrics") or "").strip()
        if not text:
            return None
        src = data.get("source")
        return text, str(src) if isinstance(src, str) and src else None

    # ---------- действия: лайки, плейлисты, UGC ----------

    async def like_track(self, video_id: str) -> None:
        await self._call("rate_song", video_id, "LIKE")

    async def unlike_track(self, video_id: str) -> None:
        await self._call("rate_song", video_id, "INDIFFERENT")

    async def dislike_track(self, video_id: str) -> None:
        await self._call("rate_song", video_id, "DISLIKE")

    async def create_playlist(self, title: str, description: str = "", privacy: str = "PRIVATE") -> YtmPlaylist:
        pid = await self._call("create_playlist", title, description, privacy)
        if not isinstance(pid, str) or not pid:
            raise YtmError(f"Не удалось создать плейлист: {pid}")
        return YtmPlaylist(id=_clean_playlist_id(pid), title=title, count=0)

    async def rename_playlist(self, playlist_id: str, title: str) -> None:
        await self._call("edit_playlist", _clean_playlist_id(playlist_id), title=title)

    async def delete_playlist(self, playlist_id: str) -> None:
        await self._call("delete_playlist", _clean_playlist_id(playlist_id))

    async def add_to_playlist(self, playlist_id: str, video_ids: list[str]) -> None:
        if not video_ids:
            return
        await self._call("add_playlist_items", _clean_playlist_id(playlist_id), video_ids, duplicates=True)

    async def remove_from_playlist(self, playlist_id: str, video_id: str, set_video_id: str) -> None:
        await self._call(
            "remove_playlist_items",
            _clean_playlist_id(playlist_id),
            [{"videoId": video_id, "setVideoId": set_video_id}],
        )

    async def upload_song(self, data: bytes, filename: str) -> str:
        """Загружает аудиофайл в раздел «Загрузки» YouTube Music (только browser-auth)."""
        if not self.can_upload:
            raise YtmUploadNotSupportedError(YTM_UPLOAD_BROWSER_ONLY)
        ext = Path(filename).suffix.lower()
        if ext not in {".mp3", ".m4a", ".wma", ".flac", ".ogg"}:
            ext = ".mp3"
        with tempfile.TemporaryDirectory(prefix="ytm-up-") as tmp:
            path = Path(tmp) / f"upload{ext}"
            path.write_bytes(data)
            status = await self._call("upload_song", str(path))
        if isinstance(status, str) and status.upper() == "STATUS_SUCCEEDED":
            return "uploaded"
        if hasattr(status, "status_code"):
            code = getattr(status, "status_code", 0)
            if code == 409:
                return "duplicate"
            if 200 <= code < 300:
                return "uploaded"
            raise YtmError(f"YouTube Music отклонил загрузку (HTTP {code})")
        return "uploaded"

    async def delete_uploaded_track(self, entity_id: str) -> None:
        if not self.can_upload:
            raise YtmUploadNotSupportedError(YTM_UPLOAD_BROWSER_ONLY)
        await self._call("delete_upload_entity", entity_id)

    # ---------- стриминг и скачивание через yt-dlp ----------

    def _ytdlp_opts(
        self,
        *,
        cookie_file: Path | None = None,
        fmt: str,
        outtmpl: str | None = None,
        player_client: list[str] | None = None,
    ) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "format": fmt,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "extract_flat": False,
            "socket_timeout": 15,
            "retries": 1,
        }
        extractor_args: dict[str, Any] = {}
        if player_client:
            extractor_args["youtube"] = {"player_client": player_client}
        if self._pot_url:
            extractor_args["youtubepot-bgutilhttp"] = {"base_url": [self._pot_url]}
        if extractor_args:
            opts["extractor_args"] = extractor_args
        if outtmpl:
            opts["outtmpl"] = outtmpl
        if self._proxy:
            opts["proxy"] = self._proxy
        if cookie_file is not None:
            opts["cookiefile"] = str(cookie_file)
        return opts

    def _fetch_pot_sync(self, content_binding: str | None = None) -> str | None:
        if not self._pot_url:
            return None
        cache_key = content_binding or "__default__"
        now = time.monotonic()
        cached = self._pot_cache.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]
        payload: dict[str, Any] = {}
        if content_binding:
            payload["content_binding"] = content_binding
        try:
            resp = requests.post(f"{self._pot_url}/get_pot", json=payload, timeout=15)
            if resp.status_code < 400:
                data = resp.json()
                token = data.get("poToken")
                if isinstance(token, str) and token:
                    self._pot_cache[cache_key] = (now + 1800, token)
                    return token
        except Exception as e:
            log.debug("POT provider %s error: %s", self._pot_url, e)
        return None

    def _get_player_js_info(self, client: Any) -> tuple[str | None, int | None, str | None]:
        now = time.monotonic()
        if self._player_js_cache and self._player_js_cache[0] > now:
            return self._player_js_cache[1], self._player_js_cache[2], self._player_js_cache[3]
        ua = (getattr(client, "headers", None) or {}).get("user-agent") or "Mozilla/5.0"
        proxies = {"http": self._proxy, "https": self._proxy} if self._proxy else None
        resp = requests.get("https://music.youtube.com/", headers={"User-Agent": ua}, proxies=proxies, timeout=10)
        m = re.search(r'"jsUrl"\s*:\s*"([^"]+base\.js)"', resp.text) or re.search(
            r'(/s/player/[a-zA-Z0-9_-]+/[^"\\]+base\.js)', resp.text,
        )
        if not m:
            return None, None, None
        pjs = m.group(1)
        if pjs.startswith("/"):
            pjs = "https://music.youtube.com" + pjs
        sts: int | None = None
        js_text: str | None = None
        try:
            js_resp = requests.get(pjs, headers={"User-Agent": ua}, proxies=proxies, timeout=15)
            js_text = js_resp.text
            m_sts = re.search(r"signatureTimestamp\s*:\s*(\d+)", js_text)
            if m_sts:
                sts = int(m_sts.group(1))
        except Exception as e:
            log.debug("Не удалось получить signatureTimestamp из %s: %s", pjs, e)
        self._player_js_cache = (now + 6 * 3600, pjs, sts, js_text)
        return pjs, sts, js_text

    def _get_player_js_url(self, client: Any) -> str | None:
        return self._get_player_js_info(client)[0]

    def _pick_audio_format(self, song: dict[str, Any], quality: int) -> dict[str, Any] | None:
        af = (song.get("streamingData") or {}).get("adaptiveFormats") or []
        audio_fmts = [
            f
            for f in af
            if (f.get("mimeType") or "").startswith("audio/")
            and (f.get("url") or f.get("signatureCipher") or f.get("cipher"))
        ]
        if not audio_fmts:
            return None
        mp4_fmts = [f for f in audio_fmts if "mp4" in (f.get("mimeType") or "")]
        pool = mp4_fmts or audio_fmts
        if quality <= 128:
            low = [f for f in pool if int(f.get("bitrate") or 0) <= 160_000]
            return max(low or pool, key=lambda f: int(f.get("bitrate") or 0))
        return max(pool, key=lambda f: int(f.get("bitrate") or 0))

    @staticmethod
    def _extract_cipher_parts(chosen: dict[str, Any]) -> tuple[str, str | None, str, str, str | None]:
        direct = chosen.get("url")
        s_param: str | None = None
        sp_param = "sig"
        if not direct:
            sc = chosen.get("signatureCipher") or chosen.get("cipher")
            if not sc:
                return "", None, sp_param, "audio/mp4", None
            sc_qs = parse_qs(str(sc), keep_blank_values=True)
            direct = (sc_qs.get("url") or [""])[0]
            s_param = (sc_qs.get("s") or [None])[0]
            sp_param = (sc_qs.get("sp") or ["sig"])[0]
        mime = (chosen.get("mimeType") or "audio/mp4").split(";", 1)[0].strip()
        qs = parse_qs(urlparse(str(direct)).query, keep_blank_values=True)
        n_val = (qs.get("n") or [None])[0]
        return str(direct), s_param, sp_param, mime, n_val

    def _solve_with_ytdlp_fallback(
        self, pjs: str, n_values: list[str], s_values: list[str],
    ) -> tuple[dict[str, str], dict[str, str]]:
        import yt_dlp
        from yt_dlp.extractor.youtube import YoutubeIE, jsc
        from yt_dlp.extractor.youtube.jsc._builtin.deno import DenoJCP
        from yt_dlp.extractor.youtube.jsc.provider import (
            JsChallengeRequest,
            JsChallengeType,
            NChallengeInput,
            SigChallengeInput,
        )

        DenoJCP._ENABLE_PREPROCESSED_PLAYER_CACHE = True
        reqs: list[JsChallengeRequest] = []
        if n_values:
            reqs.append(JsChallengeRequest(JsChallengeType.N, NChallengeInput(pjs, n_values)))
        if s_values:
            reqs.append(JsChallengeRequest(JsChallengeType.SIG, SigChallengeInput(pjs, s_values)))
        n_map: dict[str, str] = {}
        s_map: dict[str, str] = {}
        if not reqs:
            return n_map, s_map
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "js_runtimes": {"deno": {}, "node": {}},
        }
        if self._proxy:
            ydl_opts["proxy"] = self._proxy
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ie = YoutubeIE(ydl)
            director = jsc._director.initialize_jsc_director(ie)
            for item in director.bulk_solve(reqs):
                req_obj = item[0] if isinstance(item, tuple) and len(item) >= 2 else None
                resp = item[1] if isinstance(item, tuple) and len(item) >= 2 else item
                inner = getattr(resp, "response", resp)
                out = getattr(inner, "output", None)
                results = getattr(out, "results", None)
                if not isinstance(results, dict):
                    continue
                rtype = getattr(req_obj, "type", None) or getattr(inner, "type", None)
                target = n_map if rtype == JsChallengeType.N else s_map
                for k, v in results.items():
                    if isinstance(v, str) and v:
                        target[k] = v
        return n_map, s_map

    def _resolve_fast_batch_sync(
        self, video_ids: list[str], quality: int,
    ) -> dict[str, tuple[str, str, dict[str, str]]]:
        """Быстрое пачечное получение прямых потоков через get_song(sts) + постоянный Deno solver + PO Token."""
        client = self._ensure_client()
        pjs, sts, js_text = self._get_player_js_info(client)

        def _fetch_song(vid: str) -> tuple[str, Any]:
            try:
                return vid, (client.get_song(vid, signatureTimestamp=sts) if sts else client.get_song(vid))
            except Exception as e:
                log.debug("get_song failed for %s: %s", vid, e)
                return vid, None

        if len(video_ids) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(video_ids))) as pool:
                songs = dict(pool.map(_fetch_song, video_ids))
        else:
            songs = dict([_fetch_song(video_ids[0])]) if video_ids else {}

        pending: list[tuple[str, str, str | None, str, str, str | None]] = []
        n_values: list[str] = []
        s_values: list[str] = []
        for vid in video_ids:
            song = songs.get(vid)
            if not isinstance(song, dict):
                continue
            chosen = self._pick_audio_format(song, quality)
            if not chosen:
                continue
            direct, s_param, sp_param, mime, n_val = self._extract_cipher_parts(chosen)
            if not direct:
                continue
            pending.append((vid, direct, s_param, sp_param, mime, n_val))
            if n_val:
                n_values.append(n_val)
            if s_param:
                s_values.append(s_param)

        if not pending:
            return {}

        n_map: dict[str, str] = {}
        s_map: dict[str, str] = {}
        if pjs and (n_values or s_values):
            solved = _js_solver.solve_challenges(
                pjs, lambda: js_text or self._get_player_js_info(client)[2], n_values, s_values,
            )
            if solved is not None:
                n_map, s_map = solved
            else:
                n_map, s_map = self._solve_with_ytdlp_fallback(pjs, n_values, s_values)

        ua = (getattr(client, "headers", None) or {}).get("user-agent") or "Mozilla/5.0"
        hdrs = {
            "User-Agent": ua,
            "Origin": "https://music.youtube.com",
            "Referer": "https://music.youtube.com/",
        }
        out: dict[str, tuple[str, str, dict[str, str]]] = {}
        for vid, direct, s_param, sp_param, mime, n_val in pending:
            parsed = urlparse(direct)
            qs = parse_qs(parsed.query, keep_blank_values=True)
            if n_val and n_map.get(n_val):
                qs["n"] = [n_map[n_val]]
            if s_param and s_map.get(s_param):
                qs[sp_param] = [s_map[s_param]]
            pot = self._fetch_pot_sync(vid) or self._fetch_pot_sync()
            if pot:
                qs["pot"] = [pot]
            final_url = urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))
            out[vid] = (final_url, mime, dict(hdrs))
        return out

    def _resolve_ugc_sync(self, video_id: str, quality: int) -> tuple[str, str, dict[str, str]] | None:
        return self._resolve_fast_batch_sync([video_id], quality).get(video_id)

    async def prefetch_streams(self, video_ids: list[str], quality: int = 320) -> None:
        """Фоново прогревает прямые ссылки сразу для нескольких треков за один проход Deno."""
        now = time.monotonic()
        missing = [
            vid for vid in dict.fromkeys(video_ids)
            if vid and ((vid, quality) not in self._stream_cache or self._stream_cache[(vid, quality)][0] <= now)
        ][:3]
        if not missing:
            return
        async with self._sem:
            resolved = await asyncio.to_thread(self._resolve_fast_batch_sync, missing, quality)
        exp = time.monotonic() + YTM_STREAM_TTL
        for vid, tup in resolved.items():
            self._stream_cache[(vid, quality)] = (exp, *tup)

    async def get_stream_url(
        self, video_id: str, quality: int = 320, *, fresh: bool = False, is_upload: bool = False,
    ) -> tuple[str, str, dict[str, str]]:
        """Прямая ссылка на аудиопоток для плеера Mini App: (url, content_type, http_headers)."""
        key = (video_id, quality)
        if not fresh and key in self._stream_cache:
            exp, url, ctype, hdrs = self._stream_cache[key]
            if exp > time.monotonic():
                return url, ctype, hdrs

        def _extract() -> tuple[str, str, dict[str, str]]:
            import yt_dlp

            # Быстрый единый путь (get_song(sts) + постоянный Deno solver + pot-provider)
            try:
                fast = self._resolve_ugc_sync(video_id, quality)
                if fast is not None:
                    return fast
            except Exception as e:
                log.debug("Fast stream resolve failed for %s: %s", video_id, e)

            if is_upload:
                raise YtmUnavailableError("Не удалось получить поток для загруженного трека")

            # Запасной путь через yt-dlp (если get_song не отдал streamingData)
            fmt = "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"
            if quality <= 128:
                fmt = "bestaudio[ext=m4a][abr<=140]/bestaudio[abr<=140]/bestaudio[ext=m4a]/bestaudio/best"
            url = f"https://music.youtube.com/watch?v={video_id}"

            attempts: list[list[str] | None] = [["android_music"], None]
            last_err: Exception | None = None
            info: dict[str, Any] | None = None
            for clients in attempts:
                opts = self._ytdlp_opts(cookie_file=None, fmt=fmt, player_client=clients)
                try:
                    with yt_dlp.YoutubeDL(opts) as ydl:
                        res = ydl.extract_info(url, download=False)
                    if isinstance(res, dict) and res.get("url"):
                        info = res
                        break
                except Exception as e:
                    last_err = e
                    log.debug("yt-dlp %s failed for %s: %s", clients, video_id, e)
                    if "Video unavailable" in str(e) or "Private video" in str(e):
                        break

            if info is not None:
                direct = str(info["url"])
                ext = (info.get("ext") or "m4a").lower()
                ctype = {
                    "m4a": "audio/mp4",
                    "mp4": "audio/mp4",
                    "webm": "audio/webm",
                    "opus": "audio/webm",
                    "mp3": "audio/mpeg",
                }.get(ext, "audio/mp4")
                raw_hdrs = info.get("http_headers") or {}
                hdrs = {str(k): str(v) for k, v in raw_hdrs.items() if isinstance(k, str) and isinstance(v, str)}
                return direct, ctype, hdrs

            raise YtmUnavailableError(f"Не удалось получить аудиопоток: {last_err or 'нет доступных форматов'}")

        async with self._sem:
            try:
                direct, ctype, hdrs = await asyncio.to_thread(_extract)
            except YtmError:
                raise
            except Exception as e:
                raise YtmUnavailableError(f"Не удалось получить аудиопоток: {e}") from e

        self._stream_cache[key] = (time.monotonic() + YTM_STREAM_TTL, direct, ctype, hdrs)
        return direct, ctype, hdrs

    async def _fetch_cover(self, url: str | None) -> bytes | None:
        if not url:
            return None
        if cached := self._cover_cache.get(url):
            return cached
        parsed = urlparse(url)
        if parsed.scheme != "https":
            return None
        try:
            http = self._get_http()
            async with http.get(url, proxy=self._proxy, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    if len(self._cover_cache) > 128:
                        self._cover_cache.clear()
                    self._cover_cache[url] = data
                    return data
        except Exception as e:
            log.debug("Не удалось скачать обложку YTM %s: %s", url, e)
        return None

    async def _download_raw_audio(self, track: YtmTrack, quality: int) -> tuple[bytes, str, str]:
        """Скачивает сырой аудиопоток и возвращает (bytes, ext, content_type)."""
        http = self._get_http()
        for attempt in range(2):
            try:
                url, ctype, hdrs = await self.get_stream_url(
                    track.id, quality, fresh=attempt > 0, is_upload=track.is_upload,
                )
                async with http.get(url, headers=hdrs, proxy=self._proxy) as resp:
                    if resp.status < 400:
                        data = await resp.read()
                        if data:
                            ext = ".m4a" if "mp4" in ctype else (".webm" if "webm" in ctype else ".mp3")
                            return data, ext, ctype
            except YtmError:
                if attempt == 1 and track.is_upload:
                    raise
            except Exception as e:
                log.debug("Direct audio download %s attempt %s failed: %s", track.id, attempt, e)

        def _ytdlp_fallback() -> tuple[bytes, str]:
            import yt_dlp

            url = f"https://music.youtube.com/watch?v={track.id}"
            with tempfile.TemporaryDirectory(prefix="ytm-dl-") as tmp:
                outtmpl = str(Path(tmp) / "audio.%(ext)s")
                for clients in (["android_music"], None):
                    opts = self._ytdlp_opts(
                        cookie_file=None, fmt="bestaudio/best", outtmpl=outtmpl, player_client=clients,
                    )
                    try:
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            ydl.download([url])
                        files = [p for p in Path(tmp).iterdir() if p.name.startswith("audio.")]
                        if files:
                            return files[0].read_bytes(), files[0].suffix.lower()
                    except Exception:
                        pass
            raise YtmUnavailableError("Не удалось скачать трек из YouTube Music")

        async with self._sem:
            raw_bytes, ext = await asyncio.to_thread(_ytdlp_fallback)
        return raw_bytes, ext, ("audio/mp4" if ext == ".m4a" else "audio/webm")

    async def download_fast_for_chat(
        self, track: YtmTrack, max_bitrate: int | None = None,
    ) -> tuple[bytes, str, bytes | None]:
        """Быстрая подготовка трека для Telegram-чата: ремукс M4A без перекодирования (~1с) или MP3 fallback."""
        bitrate = min(max_bitrate or self.max_bitrate, 320)
        (raw_bytes, ext, ctype), cover = await asyncio.gather(
            self._download_raw_audio(track, bitrate),
            self._fetch_cover(track.cover_url),
        )
        artist = track.artists_text if track.artists else None
        if ext == ".m4a" or "mp4" in ctype:
            m4a = await remux_and_tag_m4a(
                raw_bytes, title=track.title, artist=artist, album=track.album, cover=cover,
            )
            return m4a, ".m4a", cover

        if ext != ".mp3":
            if not ffmpeg_available():
                raise YtmUnavailableError("Для конвертации аудио из YouTube Music нужен ffmpeg")
            mp3_bytes = await convert_to_mp3(raw_bytes, ext.lstrip(".") or None, bitrate=bitrate)
        else:
            mp3_bytes = raw_bytes
        tagged = tag_mp3(mp3_bytes, title=track.title, artist=artist, album=track.album, cover=cover)
        return tagged, ".mp3", cover

    async def download_tagged(self, track: YtmTrack, max_bitrate: int | None = None) -> tuple[bytes, int]:
        """Скачивает трек из YouTube Music, конвертирует в MP3 и прописывает ID3-теги + обложку."""
        bitrate = min(max_bitrate or self.max_bitrate, 320)
        (raw_bytes, ext, _), cover = await asyncio.gather(
            self._download_raw_audio(track, bitrate),
            self._fetch_cover(track.cover_url),
        )
        if ext != ".mp3":
            if not ffmpeg_available():
                raise YtmUnavailableError("Для конвертации аудио из YouTube Music нужен ffmpeg")
            mp3_bytes = await convert_to_mp3(raw_bytes, ext.lstrip(".") or None, bitrate=bitrate)
        else:
            mp3_bytes = raw_bytes

        tagged = tag_mp3(
            mp3_bytes,
            title=track.title,
            artist=track.artists_text if track.artists else None,
            album=track.album,
            cover=cover,
        )
        return tagged, bitrate
