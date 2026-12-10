"""Каждый пользователь работает со своим аккаунтом Яндекс Музыки: подставляем его клиент в обработчики."""

from __future__ import annotations

import html
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.dispatcher.flags import get_flag
from aiogram.filters import BaseFilter
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultsButton,
    Message,
    TelegramObject,
    Update,
)

from bot.accounts import Accounts
from bot.admin import Admin
from bot.callbacks import MenuCb, ModeCb, YtmAuthCb
from bot.ym import YandexNotReady
from bot.ytm import YtmNotReady
from bot.ytm_accounts import YtmAccounts

log = logging.getLogger(__name__)

LOGIN_NEEDED = (
    "🔑 <b>Сначала подключите Яндекс Музыку</b>\n\n"
    "Бот работает с вашим собственным аккаунтом Яндекса. Вход — через страницу Яндекса, "
    "пароль бот не видит. Это займёт минуту."
)
YTM_LOGIN_NEEDED = (
    "🔑 <b>Сначала подключите YouTube Music</b>\n\n"
    "Вы сейчас в режиме <b>YouTube Music</b>. Подключите свой аккаунт или переключитесь обратно на Яндекс Музыку."
)
YANDEX_PROBLEM = "⚠️ <b>Не получается подключиться к вашей Яндекс Музыке</b>\n\n{reason}"
YANDEX_DOWN = "📡 <b>Яндекс Музыка сейчас недоступна</b>\n\n{reason}"
YANDEX_WAIT = "⏳ <b>Минутку</b>\n\n{reason}"


def login_button(text: str = "🔑 Подключить Яндекс Музыку") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=text, callback_data=MenuCb(action="login").pack()),
    ]])


def ytm_login_button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔑 Подключить YouTube Music", callback_data=YtmAuthCb(action="menu").pack())],
        [InlineKeyboardButton(text="🎵 Переключиться на Яндекс Музыку", callback_data=ModeCb(target="ym").pack())],
    ])


class ModeFilter(BaseFilter):
    """Срабатывает, только когда у пользователя включён указанный режим ('ym' или 'ytm')."""

    def __init__(self, target: str) -> None:
        self.target = target

    async def __call__(
        self,
        event: TelegramObject,
        mode: str | None = None,
        store: Any = None,
        event_from_user: Any = None,
    ) -> bool:
        if mode is None:
            user = event_from_user or getattr(event, "from_user", None)
            mode = store.get_mode(user.id) if (store is not None and user is not None) else "ym"
        return mode == self.target


class AccountMiddleware(BaseMiddleware):
    """Кладёт в data["ym"] клиент Яндекса пользователя.

    Внутренняя middleware: к моменту вызова уже известно, какой обработчик сработал. Обработчикам с флагом
    public (старт, справка, вход) аккаунт не обязателен — им приходит ym=None и ym_error с причиной;
    остальным без подключённого аккаунта бот предлагает войти.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        accounts: Accounts = data["accounts"]
        ytm_accounts: YtmAccounts | None = data.get("ytm_accounts")
        store = data.get("store")
        public = bool(get_flag(data, "public"))
        mode = store.get_mode(user.id) if (user is not None and store is not None) else "ym"
        data["mode"] = mode

        if mode == "ytm":
            ytm, ytm_error = None, None
            if user is not None and ytm_accounts is not None:
                try:
                    ytm = await ytm_accounts.get(user.id)
                except YtmNotReady as e:
                    ytm_error = str(e)
            if ytm is None and not public:
                if ytm_error:
                    await _tell(event, f"⚠️ {html.escape(ytm_error)}", ytm_login_button(), alert=f"⚠️ {ytm_error}")
                else:
                    await _tell(
                        event,
                        YTM_LOGIN_NEEDED,
                        ytm_login_button(),
                        alert="🔑 Сначала подключите YouTube Music: /login",
                    )
                return None
            data["ym"] = None
            data["ym_error"] = None
            data["ytm"] = ytm
            data["ytm_error"] = ytm_error
            return await handler(event, data)

        ym, error, network, busy = None, None, False, False
        if user is not None:
            try:
                ym = await accounts.get(user.id)
            except YandexNotReady as e:
                error, network, busy = str(e), e.network, e.busy

        if ym is None and not public:
            if error and busy:
                await _tell(event, YANDEX_WAIT.format(reason=html.escape(error)), None, alert=f"⏳ {error}")
            elif error and network:  # связь с Яндексом, а не вход: кнопка «Подключить заново» только запутала бы
                await _tell(event, YANDEX_DOWN.format(reason=html.escape(error)), None, alert=f"📡 {error}")
            elif error:
                text = YANDEX_PROBLEM.format(reason=html.escape(error))
                await _tell(event, text, login_button("🔑 Подключить заново"), alert=f"⚠️ {error}")
            else:
                await _tell(event, LOGIN_NEEDED, login_button(), alert="🔑 Сначала подключите Яндекс Музыку: /login")
            return None

        data["ym"] = ym
        data["ym_error"] = error
        data["ytm"] = ytm_accounts.client(user.id) if (user is not None and ytm_accounts is not None) else None
        data["ytm_error"] = None
        return await handler(event, data)


async def _tell(event: TelegramObject, text: str, markup: InlineKeyboardMarkup | None, alert: str) -> None:
    if isinstance(event, Message):
        await event.answer(text, reply_markup=markup)
    elif isinstance(event, CallbackQuery):
        await event.answer(alert[:190], show_alert=True)
    elif isinstance(event, InlineQuery):
        button = InlineQueryResultsButton(text="🔑 Подключите Яндекс Музыку в боте", start_parameter="login")
        await event.answer([], cache_time=5, is_personal=True, button=button)


class AccessMiddleware(BaseMiddleware):
    """Внешняя middleware на все апдейты: отмечает, кто пользуется ботом, и не пускает заблокированных,
    а во время техработ или при закрытой регистрации — всех, кроме админов."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        store = data.get("store")
        if "mode" not in data:
            data["mode"] = store.get_mode(user.id) if (user is not None and store is not None) else "ym"
        admin: Admin = data["admin"]
        if user is None or user.is_bot:
            return await handler(event, data)
        admin.touch(user)
        reason = admin.check(user.id)
        if reason is None:
            return await handler(event, data)

        text = admin.reason_text(reason)
        inner = event.event if isinstance(event, Update) else event
        if isinstance(inner, Message) and admin.should_notify_denied(user.id):
            await inner.answer(text)
        elif isinstance(inner, CallbackQuery):
            await inner.answer(text[:190], show_alert=True)
        elif isinstance(inner, InlineQuery):
            button = InlineQueryResultsButton(text=text[:60], start_parameter="start")
            await inner.answer([], cache_time=60, is_personal=True, button=button)
        return None
