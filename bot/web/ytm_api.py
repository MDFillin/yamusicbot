"""HTTP API мини-приложения для режима YouTube Music."""

from __future__ import annotations

import asyncio
import logging
import socket
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import web

from bot.audio import MAX_COVER_BYTES, normalize_cover, prepare_for_upload
from bot.lyrics import fetch_lyrics
from bot.settings import get_quality
from bot.web.auth import MediaSigner
from bot.ytm import (
    YouTubeMusic,
    YtmAlbum,
    YtmArtist,
    YtmPlaylist,
    YtmTrack,
    YtmUploadNotSupportedError,
)
from bot.ytm_accounts import YtmOAuthSession

log = logging.getLogger(__name__)

routes = web.RouteTableDef()

YTM_SOURCES = {"likes", "uploads", "pl", "alb", "art"}
# Фоновые задачи полной догрузки длинных плейлистов/лайков (чтобы первый экран открывался мгновенно).
_full_loads: dict[tuple[Any, ...], asyncio.Task] = {}


# ---------- сериализация (совместима с форматом app.js и задел под перенос YM <-> YTM) ----------

def ytm_track_json(t: YtmTrack, signer: MediaSigner, user_id: int, index: int | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": t.id,
        "provider": "ytm",
        "title": t.title,
        "artists": t.artists_text,
        "artist_id": t.artist_id,
        "album_id": t.album_id,
        "album": t.album,
        "duration": (t.duration_ms or 0) // 1000,
        "cover": t.cover_url,
        "available": t.available,
        "stream": (
            f"/media/ytm/stream/{t.id}?{signer.sign('ytm_stream', user_id, t.id)}"
            f"{'&ugc=1' if t.is_upload else ''}"
        ),
        "download": f"/media/ytm/download/{t.id}?{signer.sign('ytm_download', user_id, t.id)}",
        "filename": t.filename,
        "is_upload": t.is_upload,
    }
    if t.set_video_id:
        data["set_video_id"] = t.set_video_id
    if t.entity_id:
        data["entity_id"] = t.entity_id
    if index is not None:
        data["index"] = index
    return data


def ytm_playlist_json(p: YtmPlaylist) -> dict[str, Any]:
    return {
        "ref": p.id,
        "kind": p.id,
        "provider": "ytm",
        "title": p.title,
        "count": p.count,
        "cover": p.cover_url,
        "owner": p.owner,
        "is_uploads": p.is_uploads,
    }


def ytm_album_json(a: YtmAlbum) -> dict[str, Any]:
    return {
        "id": a.id,
        "provider": "ytm",
        "title": a.title,
        "artists": a.artists,
        "year": a.year,
        "cover": a.cover_url,
    }


def ytm_artist_json(a: YtmArtist) -> dict[str, Any]:
    return {
        "id": a.id,
        "provider": "ytm",
        "name": a.name,
        "cover": a.cover_url,
    }


def ytm_login_json(session: YtmOAuthSession | None, connected: bool) -> dict[str, Any]:
    if session is None:
        return {"status": "none", "connected": connected}
    return {
        "status": session.status,
        "code": session.code,
        "url": session.url,
        "expires_in": session.expires_in,
        "error": session.error,
        "connected": connected,
    }


# ---------- авторизация YTM ----------

@routes.post("/api/ytm/login/oauth")
async def api_ytm_oauth_start(request: web.Request) -> web.Response:
    from bot.web.app import CTX, USER

    ctx = request.app[CTX]
    user_id = request[USER].id
    session = await ctx.ytm_accounts.start_oauth_login(user_id)
    return web.json_response(ytm_login_json(session, ctx.ytm_accounts.is_connected(user_id)))


@routes.get("/api/ytm/login/oauth")
async def api_ytm_oauth_status(request: web.Request) -> web.Response:
    from bot.web.app import CTX, USER

    ctx = request.app[CTX]
    user_id = request[USER].id
    session = ctx.ytm_accounts.login_session(user_id)
    return web.json_response(ytm_login_json(session, ctx.ytm_accounts.is_connected(user_id)))


@routes.delete("/api/ytm/login/oauth")
async def api_ytm_oauth_cancel(request: web.Request) -> web.Response:
    from bot.web.app import CTX, USER

    ctx = request.app[CTX]
    ctx.ytm_accounts.cancel_login(request[USER].id)
    return web.json_response({"ok": True})


@routes.post("/api/ytm/login/browser")
async def api_ytm_browser_login(request: web.Request) -> web.Response:
    from bot.web.app import CTX, USER, _json_body

    ctx = request.app[CTX]
    user_id = request[USER].id
    body = await _json_body(request)
    raw = str(body.get("headers") or "")
    ytm = await ctx.ytm_accounts.login_browser(user_id, raw)
    return web.json_response({
        "ok": True,
        "connected": True,
        "auth_type": ytm.auth_type,
        "account_name": ytm.account_name,
        "can_upload": ytm.can_upload,
    })


@routes.post("/api/ytm/logout")
async def api_ytm_logout(request: web.Request) -> web.Response:
    from bot.web.app import CTX, USER

    ctx = request.app[CTX]
    user_id = request[USER].id
    await ctx.ytm_accounts.logout(user_id)
    ctx.invalidate(user_id)
    return web.json_response({"ok": True})


@routes.delete("/api/ytm/uploads/{entity_id}")
async def api_ytm_delete_upload(request: web.Request) -> web.Response:
    from bot.web.app import CTX, USER, YTM

    ytm = request.get(YTM)
    if ytm is None:
        raise web.HTTPUnauthorized(text="Сначала подключите YouTube Music")
    entity_id = request.match_info["entity_id"]
    await ytm.delete_uploaded_track(entity_id)
    _ctx_obj = request.app[CTX]
    _ctx_obj.invalidate(request[USER].id)
    return web.json_response({"ok": True})


@routes.post("/api/ytm/prefetch")
async def api_ytm_prefetch(request: web.Request) -> web.Response:
    """Тихо прогревает stream URL следующих треков за один проход Deno, чтобы переключение было мгновенным."""
    from bot.web.app import CTX, USER, YTM, _json_body

    ytm = request.get(YTM)
    if ytm is None:
        return web.json_response({"ok": False})
    body = await _json_body(request)
    raw_ids = body.get("track_ids")
    ids: list[str] = []
    if isinstance(raw_ids, list):
        ids = [str(x).strip() for x in raw_ids if isinstance(x, str) and 0 < len(x.strip()) <= 32][:4]
    elif raw_one := str(body.get("track_id") or "").strip():
        if len(raw_one) <= 32:
            ids = [raw_one]
    if not ids:
        return web.json_response({"ok": False})
    ctx = request.app[CTX]
    quality = get_quality(ctx.store, ctx.config, request[USER].id, "stream")

    async def _warm() -> None:
        try:
            await ytm.prefetch_streams(ids, quality)
        except Exception:
            pass

    asyncio.create_task(_warm())
    return web.json_response({"ok": True})


@routes.get("/api/ytm/mixes")
async def api_ytm_mixes(request: web.Request) -> web.Response:
    from bot.web.app import CTX, USER, YTM

    ytm = request.get(YTM)
    if ytm is None:
        raise web.HTTPUnauthorized(text="Сначала подключите YouTube Music")
    ctx = request.app[CTX]
    user_id = request[USER].id
    cache_key = (user_id, "ytm_mixes")
    mixes = None if request.query.get("refresh") == "1" else ctx.sources.get(cache_key)
    if mixes is None:
        mixes = await ytm.home_mixes(limit=4)
        ctx.sources.set(cache_key, mixes)
    return web.json_response({"mixes": mixes})


@routes.post("/api/ytm/radio")
async def api_ytm_radio(request: web.Request) -> web.Response:
    from bot.web.app import CTX, USER, YTM, _json_body

    ytm = request.get(YTM)
    if ytm is None:
        raise web.HTTPUnauthorized(text="Сначала подключите YouTube Music")
    ctx = request.app[CTX]
    user_id = request[USER].id
    body = await _json_body(request)
    vid = str(body.get("video_id") or "").strip()
    pid = str(body.get("playlist_id") or "").strip()
    exclude = {str(x) for x in (body.get("exclude") or []) if x}
    if not vid and not pid:
        mixes = ctx.sources.get((user_id, "ytm_mixes"))
        if mixes is None:
            mixes = await ytm.home_mixes(limit=2)
            ctx.sources.set((user_id, "ytm_mixes"), mixes)
        pid = mixes[0]["id"] if mixes else "RDTMAK5uy_kset8DisdE7LSD4TNjEVvrKRTmG7a56sY"
    out_pl, tracks, _ = await ytm.radio_tracks(
        video_id=vid or None,
        playlist_id=pid or None,
        limit=25,
    )
    fresh = [t for t in tracks if t.id not in exclude]
    return web.json_response({
        "playlist_id": out_pl or pid,
        "tracks": [ytm_track_json(t, ctx.signer, user_id) for t in fresh],
    })


@routes.get("/api/lyrics")
async def api_lyrics(request: web.Request) -> web.Response:
    from bot.web.app import CTX, MODE, YTM

    title = (request.query.get("title") or "").strip()
    artist = (request.query.get("artist") or "").strip()
    provider = (request.query.get("provider") or request[MODE] or "ym").strip()
    track_id = (request.query.get("id") or "").strip()
    raw_dur = (request.query.get("duration") or "0").strip()
    duration = int(raw_dur) if raw_dur.isdigit() else 0
    if not title:
        return web.json_response({"synced": False, "lines": [], "plain": "", "source": None})

    ctx = request.app[CTX]
    cache_key = ("lyrics", provider, track_id or f"{artist}:{title}:{duration}")
    cached = ctx.sources.get(cache_key)
    if cached is not None:
        return web.json_response(cached)

    ytm = request.get(YTM) if provider == "ytm" else None
    data = await fetch_lyrics(
        title,
        artist,
        duration=duration,
        video_id=track_id or None,
        ytm=ytm,
    )
    ctx.sources.set(cache_key, data)
    return web.json_response(data)


# ---------- делегаты для общих ручек /api/* в режиме ytm ----------

def _schedule_full_load(
    ctx: Any,
    cache_key: tuple[Any, ...],
    ytm: YouTubeMusic,
    src: str,
    ref: str,
    user_id: int,
) -> asyncio.Task | None:
    existing = _full_loads.get(cache_key)
    if existing is not None and not existing.done():
        return existing

    async def _run() -> None:
        try:
            if src == "likes":
                total, tracks = await ytm.liked_tracks_info(limit=None)
                ctx.sources.set(cache_key, ("Мне нравится", None, None, None, total, tracks, True, ()))
                lib = ctx.sources.get((user_id, "ytm_lib"))
                if isinstance(lib, dict):
                    lib["liked_ids"] = sorted({t.id for t in tracks})
                    lib["liked_total"] = total
            elif src == "pl":
                pl, tracks = await ytm.playlist_tracks(ref, limit=None)
                total = pl.count or len(tracks)
                ctx.sources.set(cache_key, (pl.title, None, pl.cover_url, pl.id, total, tracks, True, ()))
            elif src == "art":
                art, total, tracks, albums, _ = await ytm.artist_full(ref, limit=None)
                ctx.sources.set(cache_key, (art.name, None, art.cover_url, None, total, tracks, True, albums))
        except Exception as e:
            log.debug("Фоновая догрузка YTM %s/%s не удалась: %s", src, ref, e)
        finally:
            _full_loads.pop(cache_key, None)

    task = asyncio.create_task(_run())
    _full_loads[cache_key] = task
    return task


async def handle_ytm_library(request: web.Request, ytm: YouTubeMusic) -> web.Response:
    from bot.web.app import CTX, USER

    ctx = request.app[CTX]
    user_id = request[USER].id
    cache_key = (user_id, "ytm_lib")
    cached = ctx.sources.get(cache_key)
    if cached is not None:
        return web.json_response(cached)

    tasks: list[Any] = [ytm.playlists(limit=100), ytm.liked_tracks_info(limit=50)]
    if ytm.can_upload:
        tasks.append(ytm.uploaded_tracks(limit=500))
    results = await asyncio.gather(*tasks)
    playlists = results[0]
    liked_total, liked = results[1]
    uploads = results[2] if len(results) > 2 else []

    # Прогреваем кэш источников, чтобы открытие «Мне нравится» и «Загрузок» было мгновенным
    likes_key = (user_id, "ytm_src", "likes", "")
    is_complete = len(liked) >= liked_total
    ctx.sources.set(likes_key, ("Мне нравится", None, None, None, liked_total, liked, is_complete, ()))
    if ytm.can_upload:
        up_entry = ("Загруженные треки", None, None, None, len(uploads), uploads, True, ())
        ctx.sources.set((user_id, "ytm_src", "uploads", ""), up_entry)

    items = [ytm_playlist_json(p) for p in playlists]
    if ytm.can_upload:
        items.insert(0, ytm_playlist_json(
            YtmPlaylist(id="UPLOADS", title="Загруженные треки", count=len(uploads), is_uploads=True)
        ))
    payload = {
        "liked_ids": sorted({t.id for t in liked}),
        "liked_total": liked_total,
        "playlists": items,
    }
    ctx.sources.set(cache_key, payload)
    return web.json_response(payload)


async def handle_ytm_source(request: web.Request, ytm: YouTubeMusic) -> web.Response:
    from bot.web.app import CTX, PAGE_LIMIT, USER

    ctx = request.app[CTX]
    user_id = request[USER].id
    src = request.match_info["src"]
    if src not in YTM_SOURCES:
        raise web.HTTPNotFound(text="Неизвестный список")
    ref = request.query.get("ref", "")
    offset = max(int(request.query.get("offset", 0)), 0)
    limit = min(max(int(request.query.get("limit", 50)), 1), PAGE_LIMIT)

    is_up = src == "pl" and ref == "UPLOADS"
    norm_src = "uploads" if is_up else src
    norm_ref = "" if is_up else ref
    cache_key = (user_id, "ytm_src", norm_src, norm_ref)
    cached = ctx.sources.get(cache_key)
    if cached is not None:
        title, subtitle, cover, own_kind, total, tracks, complete, albums = cached
    else:
        title, subtitle, cover, own_kind, complete, albums = "", None, None, None, True, ()
        if norm_src == "likes":
            title = "Мне нравится"
            total, tracks = await ytm.liked_tracks_info(limit=100)
            complete = len(tracks) >= total
        elif norm_src == "uploads":
            title = "Загруженные треки"
            tracks = await ytm.uploaded_tracks(limit=None)
            total = len(tracks)
        elif norm_src == "pl":
            pl, tracks = await ytm.playlist_tracks(norm_ref, limit=100)
            title, cover, own_kind = pl.title, pl.cover_url, pl.id
            total = pl.count or len(tracks)
            complete = len(tracks) >= total
        elif norm_src == "alb":
            alb, tracks = await ytm.album_tracks(norm_ref)
            title, subtitle, cover = alb.title, alb.artists or None, alb.cover_url
            total = len(tracks)
        else:  # art
            art, total, tracks, albums_list, songs_pl_id = await ytm.artist_full(norm_ref, limit=100)
            title, cover = art.name, art.cover_url
            albums = albums_list
            complete = not songs_pl_id or len(tracks) >= total
        ctx.sources.set(cache_key, (title, subtitle, cover, own_kind, total, tracks, complete, albums))

    # Если плейлист/лайки/артист больше первого батча — догружаем целиком в фоне;
    # если юзер уже доскроллил за границу первого батча — дожидаемся полной догрузки.
    if not complete and norm_src in ("likes", "pl", "art"):
        task = _schedule_full_load(ctx, cache_key, ytm, norm_src, norm_ref, user_id)
        if offset + limit > len(tracks) and task is not None:
            await task
            refreshed = ctx.sources.get(cache_key)
            if refreshed is not None:
                title, subtitle, cover, own_kind, total, tracks, complete, albums = refreshed

    page = tracks[offset : offset + limit]
    payload: dict[str, Any] = {
        "src": src,
        "ref": ref,
        "provider": "ytm",
        "title": title,
        "subtitle": subtitle,
        "cover": cover,
        "total": total,
        "own_kind": own_kind,
        "offset": offset,
        "tracks": [ytm_track_json(t, ctx.signer, user_id, offset + i) for i, t in enumerate(page)],
    }
    if albums:
        payload["albums"] = [ytm_album_json(a) for a in albums]
    return web.json_response(payload)


async def handle_ytm_search(request: web.Request, ytm: YouTubeMusic) -> web.Response:
    from bot.web.app import CTX, USER

    query = request.query.get("q", "").strip()[:200]
    type_ = request.query.get("type", "track")
    if type_ not in {"track", "album", "artist", "playlist"}:
        raise web.HTTPBadRequest(text="Неизвестный тип поиска")
    if not query:
        return web.json_response({"type": type_, "items": []})
    ctx = request.app[CTX]
    user_id = request[USER].id
    found = await ytm.search_kind(query, type_, limit=25)
    if type_ == "track":
        items = [ytm_track_json(t, ctx.signer, user_id) for t in found]
    elif type_ == "album":
        items = [ytm_album_json(a) for a in found]
    elif type_ == "artist":
        items = [ytm_artist_json(a) for a in found]
    else:
        items = [ytm_playlist_json(p) for p in found]
    return web.json_response({"type": type_, "items": items, "corrected": None})


async def handle_ytm_upload(request: web.Request, ytm: YouTubeMusic) -> web.Response:
    from bot.web.app import CTX, MAX_JSON_BYTES, USER, _part_chunks, _read_limited, parse_meta

    ctx = request.app[CTX]
    user_id = request[USER].id
    if not ytm.can_upload:
        raise YtmUploadNotSupportedError(
            "Загрузка своих треков в YouTube Music работает только при входе через браузер (cookie)."
        )
    reader = await request.multipart()
    fields: dict[str, str] = {}
    file_name, data, cover = None, b"", None
    while (part := await reader.next()) is not None:
        if part.name == "file":
            file_name = part.filename or "track.mp3"
            data = await _read_limited(_part_chunks(part), request.client_max_size, "Файл")
        elif part.name == "cover":
            try:
                cover = await _read_limited(_part_chunks(part), MAX_COVER_BYTES, "Обложка")
            except web.HTTPRequestEntityTooLarge as e:
                raise web.HTTPBadRequest(text="Обложка больше 10 МБ") from e
        elif part.name:
            if len(fields) >= 20:
                raise web.HTTPBadRequest(text="Слишком много полей")
            raw = await _read_limited(_part_chunks(part), MAX_JSON_BYTES, "Поле")
            fields[part.name] = raw.decode("utf-8", errors="replace").strip()
    if not file_name or not data:
        raise web.HTTPBadRequest(text="Файл не передан")
    edit = parse_meta(fields, await normalize_cover(cover) if cover else None)
    name, prepared, notes = await prepare_for_upload(
        file_name,
        data,
        edit=edit,
        fallback_artist=fields.get("fallback_artist") or None,
        fallback_title=fields.get("fallback_title") or None,
    )
    status = await ytm.upload_song(prepared, name)
    ctx.admin.count(user_id, "upload")
    ctx.invalidate(user_id)
    if status == "duplicate":
        notes.append("Трек уже был загружен ранее в раздел «Загрузки» YouTube Music")
    return web.json_response({"name": name, "notes": notes, "provider": "ytm", "status": status})


# ---------- медиа-прокси (стрим и скачивание YTM) ----------

async def _ytm_media_account(request: web.Request, kind: str) -> tuple[int, YouTubeMusic, str]:
    from bot.web.app import CTX

    ctx = request.app[CTX]
    track_id = request.match_info["track_id"]
    user = request.query.get("u", "")
    if not user.isdigit() or not ctx.signer.verify(
        kind, int(user), track_id, request.query.get("exp"), request.query.get("sig"),
    ):
        raise web.HTTPForbidden(text="Ссылка недействительна или устарела")
    if ctx.admin.check(int(user)) is not None:
        raise web.HTTPForbidden(text="Доступ закрыт")
    ytm = await ctx.ytm_accounts.get(int(user))
    if ytm is None:
        raise web.HTTPForbidden(text="Аккаунт YouTube Music отключён")
    return int(user), ytm, track_id


@routes.get(r"/media/ytm/stream/{track_id:[\w.\-]+}")
async def media_ytm_stream(request: web.Request) -> web.StreamResponse:
    from bot.web.app import CTX

    ctx = request.app[CTX]
    user_id, ytm, track_id = await _ytm_media_account(request, "ytm_stream")
    quality = get_quality(ctx.store, ctx.config, user_id, "stream")
    is_upload = request.query.get("ugc") == "1"
    range_hdr = request.headers.get("Range")

    if ctx.ytm_http is None or ctx.ytm_http.closed:
        ctx.ytm_http = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(family=socket.AF_INET, limit=32),
            timeout=aiohttp.ClientTimeout(total=None, sock_read=60),
        )

    upstream = None
    ctype = "audio/mp4"
    for attempt in range(2):
        url, ctype, yt_headers = await ytm.get_stream_url(
            track_id, quality, fresh=attempt > 0, is_upload=is_upload,
        )
        req_headers = dict(yt_headers)
        if range_hdr:
            req_headers["Range"] = range_hdr
        upstream = await ctx.ytm_http.get(url, headers=req_headers, proxy=ctx.config.ytm_proxy)
        if upstream.status < 400 or attempt == 1:
            break
        upstream.release()
    try:
        if upstream is None or upstream.status >= 400:
            code = upstream.status if upstream is not None else 502
            raise web.HTTPBadGateway(text=f"YouTube Music ответил {code}")
        resp = web.StreamResponse(status=upstream.status)
        for name in ("Content-Length", "Content-Range"):
            if name in upstream.headers:
                resp.headers[name] = upstream.headers[name]
        resp.content_type = ctype
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Cache-Control"] = "private, max-age=1800"
        try:
            await resp.prepare(request)
            async for chunk in upstream.content.iter_chunked(64 * 1024):
                await resp.write(chunk)
            await resp.write_eof()
        except (ConnectionResetError, aiohttp.ClientConnectionError):
            pass
        return resp
    finally:
        if upstream is not None:
            upstream.release()


@routes.get(r"/media/ytm/download/{track_id:[\w.\-]+}")
async def media_ytm_download(request: web.Request) -> web.Response:
    from bot.web.app import CTX

    ctx = request.app[CTX]
    user_id, ytm, track_id = await _ytm_media_account(request, "ytm_download")
    track = await ytm.get_track(track_id)
    if track is None:
        raise web.HTTPNotFound(text="Трек не найден")
    ctx.admin.check_limit(user_id, "download")
    async with ctx.download_slots:
        data, _ = await ytm.download_tagged(track, get_quality(ctx.store, ctx.config, user_id, "download"))
    ctx.admin.count(user_id, "download")
    return web.Response(body=data, content_type="audio/mpeg", headers={
        "Content-Disposition": f"attachment; filename=\"track.mp3\"; filename*=UTF-8''{quote(track.filename)}",
        "Access-Control-Allow-Origin": "https://web.telegram.org",
    })
