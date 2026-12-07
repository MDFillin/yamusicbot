"""Поиск и разбор текстов песен (синхронизированные LRC для караоке + обычный текст).

Основной источник — открытый API LRCLIB (`https://lrclib.net`), работающий как для
Яндекс Музыки, так и для YouTube Music. Если синхронизированного или обычного текста
там нет и трек из YouTube Music, используется встроенный текст YouTube Music.
"""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from bot.ytm import YouTubeMusic

log = logging.getLogger(__name__)

_LRCLIB_BASE = "https://lrclib.net/api"
_HEADERS = {"User-Agent": "yamusicbot/1.0 (Telegram Mini App)"}
_TIMEOUT = aiohttp.ClientTimeout(total=8)
_LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_PAREN_SUFFIX_RE = re.compile(
    r"\s*[\(\[](?:feat\.|ft\.|slowed|reverb|remix|sped up|official|remaster|live|version|edit)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_FEAT_ARTIST_RE = re.compile(r"\s*(?:,|&|feat\.|ft\.|featuring|×|x)\s*", re.IGNORECASE)


def parse_lrc(lrc: str) -> list[dict[str, Any]]:
    """Разбирает текст формата LRC в отсортированный список `{t, text}`."""
    if not lrc:
        return []
    entries: list[dict[str, Any]] = []
    for raw_line in lrc.splitlines():
        matches = list(_LRC_TAG_RE.finditer(raw_line))
        if not matches:
            continue
        body = _LRC_TAG_RE.sub("", raw_line).strip()
        if not body:
            continue
        for m in matches:
            mins = int(m.group(1))
            secs = int(m.group(2))
            frac_s = m.group(3)
            frac = int(frac_s) / (10 ** len(frac_s)) if frac_s else 0.0
            entries.append({"t": round(mins * 60 + secs + frac, 3), "text": body})
    entries.sort(key=lambda item: item["t"])
    return entries


def _clean_title(title: str) -> str:
    cleaned = _PAREN_SUFFIX_RE.sub("", title).strip()
    return cleaned or title.strip()


def _primary_artist(artist: str) -> str:
    parts = _FEAT_ARTIST_RE.split(artist.strip(), maxsplit=1)
    return (parts[0] if parts and parts[0] else artist).strip()


async def _lrclib_json(
    session: aiohttp.ClientSession,
    path: str,
    params: dict[str, Any],
) -> Any:
    try:
        async with session.get(f"{_LRCLIB_BASE}/{path}", params=params, headers=_HEADERS, timeout=_TIMEOUT) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as e:
        log.debug("LRCLIB %s ошибка для %s: %s", path, params.get("track_name"), e)
        return None


def _pick_search_hit(hits: list[Any], duration: int) -> dict[str, Any] | None:
    dicts = [h for h in hits if isinstance(h, dict) and (h.get("syncedLyrics") or h.get("plainLyrics"))]
    if not dicts:
        return None

    def _score(item: dict[str, Any]) -> tuple[int, float]:
        has_sync = 0 if item.get("syncedLyrics") else 1
        dur = item.get("duration")
        diff = abs(float(dur) - duration) if duration > 0 and isinstance(dur, (int, float)) else 0.0
        return (has_sync, diff)

    dicts.sort(key=_score)
    best = dicts[0]
    best_dur = best.get("duration")
    # Если длительность указана и лучший с синхрой отличается больше чем на 20с, а без синхры совпадает — не путаем
    if duration > 0 and isinstance(best_dur, (int, float)) and abs(float(best_dur) - duration) > 25:
        for alt in dicts[1:]:
            alt_dur = alt.get("duration")
            if isinstance(alt_dur, (int, float)) and abs(float(alt_dur) - duration) <= 15:
                return alt
    return best


def _from_lrclib_record(rec: dict[str, Any]) -> dict[str, Any] | None:
    synced_raw = str(rec.get("syncedLyrics") or "").strip()
    plain_raw = str(rec.get("plainLyrics") or "").strip()
    lines = parse_lrc(synced_raw) if synced_raw else []
    if not lines and not plain_raw:
        return None
    if not plain_raw and lines:
        plain_raw = "\n".join(line["text"] for line in lines)
    return {
        "synced": bool(lines),
        "lines": lines,
        "plain": plain_raw,
        "source": "LRCLIB",
    }


async def fetch_lyrics(
    title: str,
    artist: str,
    *,
    duration: int = 0,
    video_id: str | None = None,
    ytm: YouTubeMusic | None = None,
) -> dict[str, Any]:
    """Ищет текст песни (предпочтительно караоке LRC), возвращая единый JSON-словарь."""
    t_clean = title.strip()
    a_clean = artist.strip()
    if t_clean and a_clean:
        async with aiohttp.ClientSession() as session:
            params: dict[str, Any] = {"track_name": t_clean, "artist_name": a_clean}
            if duration > 0:
                params["duration"] = int(duration)
            exact = await _lrclib_json(session, "get", params)
            if isinstance(exact, dict):
                parsed = _from_lrclib_record(exact)
                if parsed and parsed["synced"]:
                    return parsed
                fallback_plain = parsed
            else:
                fallback_plain = None

            q_title = _clean_title(t_clean)
            q_artist = _primary_artist(a_clean)
            hits = await _lrclib_json(session, "search", {"track_name": q_title, "artist_name": q_artist})
            if isinstance(hits, list) and hits:
                hit = _pick_search_hit(hits, duration)
                if hit:
                    parsed_hit = _from_lrclib_record(hit)
                    if parsed_hit and (parsed_hit["synced"] or not fallback_plain):
                        return parsed_hit
            if fallback_plain:
                return fallback_plain

    if ytm is not None and video_id:
        plain = await ytm.get_plain_lyrics(video_id)
        if plain is not None:
            text, src = plain
            return {"synced": False, "lines": [], "plain": text, "source": src or "YouTube Music"}

    return {"synced": False, "lines": [], "plain": "", "source": None}
