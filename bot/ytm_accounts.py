"""Аккаунты YouTube Music пользователей бота: OAuth (по коду) и Browser-куки (для загрузки UGC)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import requests

from bot.storage import Storage
from bot.ytm import YouTubeMusic, YtmAuthError, YtmError, YtmNotReady

log = logging.getLogger(__name__)

MIN_OAUTH_INTERVAL = 10  # сек
MIN_POLL_INTERVAL = 2  # сек

_REQUIRED_COOKIE_MARKERS = ("SAPISID=", "__Secure-3PAPISID=", "__Secure-1PAPISID=")
_ALLOWED_HEADERS = {
    "cookie",
    "authorization",
    "x-goog-authuser",
    "x-goog-visitor-id",
    "x-origin",
    "origin",
    "referer",
    "user-agent",
    "accept",
    "accept-language",
}


class YtmLoginError(RuntimeError):
    """Вход в YouTube Music не удался; текст — объяснение для человека."""


def _consume_exception(future: asyncio.Future) -> None:
    if not future.cancelled():
        future.exception()


def parse_browser_headers(raw: str) -> dict[str, str]:
    """Разбирает заголовки браузера из DevTools (raw headers, Copy as cURL или JSON) в dict для ytmusicapi."""
    text = raw.strip()
    if not text:
        raise YtmLoginError("Вставьте заголовки запроса из браузера (Copy as cURL или Request Headers)")

    headers: dict[str, str] = {}

    # 1. JSON-формат (уже экспортированный browser.json)
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError as e:
            raise YtmLoginError(f"Некорректный JSON заголовков: {e}") from None
        if not isinstance(parsed, dict):
            raise YtmLoginError("JSON должен быть объектом с заголовками")
        for k, v in parsed.items():
            if isinstance(k, str) and isinstance(v, str) and v.strip():
                headers[k.lower().strip()] = v.strip()

    # 2. Copy as cURL (bash или Windows cmd)
    elif re.match(r"^curl(\.exe)?\s", text, re.IGNORECASE):
        normalized = text.replace("\\\r\n", " ").replace("\\\n", " ").replace("^\r\n", " ").replace("^\n", " ")
        # Windows Copy as cURL экранирует кавычки как ^"
        normalized = normalized.replace('^"', '"').replace("^&", "&").replace("^%", "%")
        try:
            tokens = shlex.split(normalized, posix=True)
        except ValueError:
            tokens = re.findall(r"-H\s+['\"]([^'\"]+)['\"]", normalized)
            for h in tokens:
                if ":" in h:
                    k, v = h.split(":", 1)
                    headers[k.lower().strip()] = v.strip()
        else:
            i = 0
            while i < len(tokens):
                tok = tokens[i]
                if tok in ("-H", "--header") and i + 1 < len(tokens):
                    h = tokens[i + 1]
                    if ":" in h:
                        k, v = h.split(":", 1)
                        headers[k.lower().strip()] = v.strip()
                    i += 2
                elif tok in ("-b", "--cookie") and i + 1 < len(tokens):
                    headers["cookie"] = tokens[i + 1].strip()
                    i += 2
                else:
                    i += 1

    # 3. Сырые HTTP-заголовки (построчно Key: Value) или одна строка cookie
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith(":"):
                continue
            if ":" in line:
                k, v = line.split(":", 1)
                key = k.lower().strip()
                if key in _ALLOWED_HEADERS or key.startswith("x-goog-"):
                    headers[key] = v.strip()
        if "cookie" not in headers and any(m in text for m in _REQUIRED_COOKIE_MARKERS):
            headers["cookie"] = text

    cookie = headers.get("cookie", "")
    if not cookie or not any(m in cookie for m in _REQUIRED_COOKIE_MARKERS):
        raise YtmLoginError(
            "В заголовках не найдена авторизационная cookie YouTube (SAPISID). "
            "Откройте music.youtube.com, войдите в аккаунт и скопируйте запрос (например, browse) "
            "через DevTools → Network → Copy as cURL."
        )

    clean: dict[str, str] = {
        "cookie": cookie,
        "x-goog-authuser": headers.get("x-goog-authuser", "0"),
        "origin": "https://music.youtube.com",
        "x-origin": "https://music.youtube.com",
        "user-agent": headers.get(
            "user-agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        ),
        "accept": "*/*",
        "accept-language": headers.get("accept-language", "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7"),
    }
    for extra in ("authorization", "x-goog-visitor-id"):
        if extra in headers:
            clean[extra] = headers[extra]
    return clean


@dataclass
class YtmOAuthSession:
    """Вход в YouTube Music по коду Google OAuth (TV / Limited Input)."""

    code: str
    url: str
    expires_at: float
    result: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    task: asyncio.Task | None = None

    def __post_init__(self) -> None:
        self.result.add_done_callback(_consume_exception)

    @property
    def status(self) -> str:
        if not self.result.done():
            return "pending"
        if self.result.cancelled():
            return "cancelled"
        return "failed" if self.result.exception() else "done"

    @property
    def error(self) -> str | None:
        return str(self.result.exception()) if self.status == "failed" else None

    @property
    def expires_in(self) -> int:
        return max(0, round(self.expires_at - time.monotonic()))

    async def wait(self) -> YouTubeMusic:
        return await asyncio.shield(self.result)


class YtmAccounts:
    """Управление аккаунтами YouTube Music (кэш клиентов + OAuth и Browser-вход)."""

    def __init__(
        self,
        store: Storage,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        proxy: str | None = None,
        pot_url: str | None = None,
        max_bitrate: int = 320,
        factory: Callable[[str, dict[str, Any]], YouTubeMusic] | None = None,
    ) -> None:
        self._store = store
        self._client_id = client_id
        self._client_secret = client_secret
        self._proxy = proxy
        self._pot_url = pot_url
        self._max_bitrate = max_bitrate
        self._factory = factory or (
            lambda auth_type, creds: YouTubeMusic(
                auth_type,
                creds,
                oauth_client_id=client_id,
                oauth_client_secret=client_secret,
                proxy=proxy,
                pot_url=pot_url,
                max_bitrate=max_bitrate,
            )
        )
        self._clients: dict[int, YouTubeMusic] = {}
        self._logins: dict[int, YtmOAuthSession] = {}
        self._login_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._code_times: dict[int, float] = {}

    @property
    def oauth_available(self) -> bool:
        return bool(self._client_id and self._client_secret)

    @property
    def loaded(self) -> int:
        return len(self._clients)

    def is_connected(self, user_id: int) -> bool:
        return user_id in self._clients or self._store.get_ytm_account(user_id) is not None

    def account_info(self, user_id: int) -> tuple[str, str | None] | None:
        """(auth_type, account_name) или None."""
        row = self._store.get_ytm_account(user_id)
        if row is None:
            return None
        return row[0], row[2]

    def client(self, user_id: int) -> YouTubeMusic | None:
        ytm = self._clients.get(user_id)
        if ytm is None:
            row = self._store.get_ytm_account(user_id)
            if row is None:
                return None
            auth_type, creds, name = row
            ytm = self._factory(auth_type, creds)
            ytm.account_name = name
            self._clients[user_id] = ytm
        return ytm

    async def get(self, user_id: int) -> YouTubeMusic | None:
        return self.client(user_id)

    async def reset(self, user_id: int) -> None:
        ytm = self._clients.pop(user_id, None)
        if ytm is not None and hasattr(ytm, "close"):
            await ytm.close()

    async def logout(self, user_id: int) -> bool:
        self.cancel_login(user_id)
        ytm = self._clients.pop(user_id, None)
        if ytm is not None and hasattr(ytm, "close"):
            await ytm.close()
        return self._store.delete_ytm_account(user_id)

    # ---------- вход через браузер (cookie / cURL) ----------

    async def login_browser(self, user_id: int, raw_headers: str) -> YouTubeMusic:
        headers = parse_browser_headers(raw_headers)
        ytm = self._factory("browser", headers)
        try:
            name = await ytm.verify()
        except YtmAuthError as e:
            raise YtmLoginError(str(e)) from None
        except YtmNotReady as e:
            raise YtmLoginError(str(e)) from None
        except YtmError as e:
            raise YtmLoginError(f"Не удалось проверить вход в YouTube Music: {e}") from None

        self.cancel_login(user_id)
        self._store.set_ytm_account(user_id, "browser", headers, name)
        self._clients[user_id] = ytm
        return ytm

    # ---------- вход по коду Google OAuth ----------

    def login_session(self, user_id: int) -> YtmOAuthSession | None:
        return self._logins.get(user_id)

    def cancel_login(self, user_id: int) -> None:
        session = self._logins.pop(user_id, None)
        if session is None:
            return
        if session.task and not session.task.done():
            session.task.cancel()
        if not session.result.done():
            session.result.cancel()

    async def start_oauth_login(self, user_id: int) -> YtmOAuthSession:
        if not self.oauth_available:
            raise YtmLoginError(
                "Вход по коду OAuth не настроен на сервере (нужны YTM_CLIENT_ID и YTM_CLIENT_SECRET). "
                "Используйте вход через браузер."
            )
        async with self._login_locks[user_id]:
            existing = self._logins.get(user_id)
            if existing is not None and existing.status == "pending" and existing.expires_in > 30:
                return existing
            now = time.monotonic()
            if now - self._code_times.get(user_id, 0) < MIN_OAUTH_INTERVAL:
                raise YtmLoginError("Подождите пару секунд перед запросом нового кода")
            self._code_times[user_id] = now

            def _request_code() -> tuple[Any, dict[str, Any]]:
                from ytmusicapi import OAuthCredentials

                s = requests.Session()
                if self._proxy:
                    s.proxies = {"http": self._proxy, "https": self._proxy}
                oauth = OAuthCredentials(client_id=self._client_id, client_secret=self._client_secret, session=s)
                return oauth, oauth.get_code()

            try:
                oauth, data = await asyncio.to_thread(_request_code)
            except Exception as e:
                raise YtmLoginError(f"Google не выдал код входа: {e}") from None

            user_code = str(data.get("user_code") or "")
            url = str(data.get("verification_url") or "https://www.google.com/device")
            device_code = str(data.get("device_code") or "")
            expires_in = int(data.get("expires_in") or 600)
            interval = max(MIN_POLL_INTERVAL, int(data.get("interval") or 5))
            if not user_code or not device_code:
                raise YtmLoginError("Google вернул неполный ответ при запросе кода")

            self.cancel_login(user_id)
            session = YtmOAuthSession(code=user_code, url=url, expires_at=time.monotonic() + expires_in)
            session.task = asyncio.create_task(self._poll_oauth(user_id, session, oauth, device_code, interval))
            self._logins[user_id] = session
            return session

    async def _poll_oauth(
        self,
        user_id: int,
        session: YtmOAuthSession,
        oauth: Any,
        device_code: str,
        interval: int,
    ) -> None:
        try:
            while time.monotonic() < session.expires_at:
                await asyncio.sleep(interval)
                try:
                    raw = await asyncio.to_thread(oauth.token_from_code, device_code)
                except Exception as e:
                    text = str(e).lower()
                    if "authorization_pending" in text:
                        continue
                    if "slow_down" in text:
                        interval += 2
                        continue
                    if "access_denied" in text:
                        raise YtmLoginError("Вход отклонён на странице Google") from None
                    if "expired" in text:
                        raise YtmLoginError("Код истёк — запросите новый") from None
                    raise YtmLoginError(f"Google не подтвердил вход: {e}") from None

                if isinstance(raw, dict) and raw.get("access_token"):
                    token_dict = dict(raw)
                    token_dict.setdefault("expires_at", int(time.time()) + int(token_dict.get("expires_in") or 3600))
                    ytm = self._factory("oauth", token_dict)
                    name = await ytm.verify()
                    self._store.set_ytm_account(user_id, "oauth", token_dict, name)
                    self._clients[user_id] = ytm
                    if not session.result.done():
                        session.result.set_result(ytm)
                    return

            raise YtmLoginError("Код истёк — запросите новый")
        except asyncio.CancelledError:
            if not session.result.done():
                session.result.cancel()
            raise
        except Exception as e:
            if not session.result.done():
                session.result.set_exception(e if isinstance(e, YtmLoginError) else YtmLoginError(str(e)))

    async def close(self) -> None:
        for uid in list(self._logins):
            self.cancel_login(uid)
        for ytm in list(self._clients.values()):
            if hasattr(ytm, "close"):
                await ytm.close()
        self._clients.clear()
