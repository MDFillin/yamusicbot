from __future__ import annotations

import html
import logging
import os
import secrets
import sys
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommandScopeChat,
    ErrorEvent,
    MenuButtonDefault,
    MenuButtonWebApp,
    User,
    WebAppInfo,
)
from aiogram.utils.token import TokenValidationError
from aiohttp import web
from yandex_music.exceptions import UnauthorizedError, YandexMusicError

from bot import net
from bot.accounts import Accounts
from bot.admin import Admin, LimitReached
from bot.audio import ffmpeg_available
from bot.commands import ADMIN_COMMANDS, COMMANDS
from bot.config import Config, ConfigError, load_config
from bot.crypto import TokenCipher
from bot.handlers import build_router
from bot.handlers.upload import UploadQueue
from bot.listening import Listening
from bot.live import LiveTracker
from bot.middlewares import AccessMiddleware, AccountMiddleware
from bot.placer import TopPlacer
from bot.sender import TrackSender
from bot.shared import SharedPlaylists
from bot.storage import Storage
from bot.web.app import create_app
from bot.ym import YANDEX_BUSY, YANDEX_UNREACHABLE, close_api_session, is_busy, is_network_error
from bot.ytm import YtmAuthError, YtmError, YtmNotReady
from bot.ytm_accounts import YtmAccounts

log = logging.getLogger("bot")

# Что видит человек, впервые открыв бота (ставим, только если владелец не задал своё в @BotFather).
DESCRIPTION = (
    "🎧 Бот для Яндекс Музыки\n\n"
    "• Медиатека в удобном приложении: плейлисты, «Мне нравится», поиск и плеер\n"
    "• Скачивание треков, альбомов и плейлистов в MP3\n"
    "• Загрузка своих аудиофайлов прямо в Яндекс Музыку\n\n"
    "Нажмите «Старт» и подключите свой аккаунт Яндекса."
)
SHORT_DESCRIPTION = "Слушайте, скачивайте и загружайте музыку в свою Яндекс Музыку"
REVOKED = "⚠️ Яндекс Музыка не приняла ваш вход — возможно, он устарел или отозван. Подключите аккаунт заново: /login"


def build_bot(config: Config) -> Bot:
    session_kwargs: dict[str, Any] = {}
    if config.bot_api_url:
        session_kwargs["api"] = TelegramAPIServer.from_base(config.bot_api_url, is_local=config.bot_api_local)
    if config.telegram_proxy:
        session_kwargs["proxy"] = config.telegram_proxy
    session = AiohttpSession(**session_kwargs) if session_kwargs else None
    return Bot(config.bot_token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))


def build_dependencies(config: Config, bot: Bot, accounts: Accounts, store: Storage,
                       placer: TopPlacer | None = None, admin: Admin | None = None,
                       listening: Listening | None = None, shared: SharedPlaylists | None = None,
                       ytm_accounts: YtmAccounts | None = None) -> dict[str, Any]:
    """Объекты, которые aiogram подставляет в обработчики по имени аргумента (ym/ytm — AccountMiddleware)."""
    admin = admin or Admin(config, store, accounts, bot)
    listening = listening or Listening(store, accounts, admin, bot, config)
    ytm_accounts = ytm_accounts or YtmAccounts(
        store,
        client_id=config.ytm_client_id,
        client_secret=config.ytm_client_secret,
        proxy=config.ytm_proxy,
        pot_url=config.ytm_pot_url,
        max_bitrate=config.max_bitrate,
    )
    return {
        "shared": shared or SharedPlaylists(store, accounts, bot),
        "config": config,
        "accounts": accounts,
        "ytm_accounts": ytm_accounts,
        "store": store,
        "admin": admin,
        "listening": listening,
        "sender": TrackSender(bot, store, config, admin),
        "uploads": UploadQueue(admin),
        "placer": placer or TopPlacer(),
    }


def build_dispatcher(config: Config, bot: Bot, accounts: Accounts, store: Storage,
                     placer: TopPlacer | None = None, admin: Admin | None = None,
                     listening: Listening | None = None, shared: SharedPlaylists | None = None,
                     ytm_accounts: YtmAccounts | None = None) -> Dispatcher:
    dp = Dispatcher(
        storage=MemoryStorage(),
        **build_dependencies(config, bot, accounts, store, placer, admin, listening, shared, ytm_accounts),
    )

    # Кто пользуется ботом; заблокированных, а в техработы — всех, кроме админов, дальше не пускаем.
    dp.update.outer_middleware(AccessMiddleware())
    # У каждого свой аккаунт Яндекса: middleware подставляет его клиент или предлагает войти.
    account = AccountMiddleware()
    for observer in (dp.message, dp.callback_query, dp.inline_query, dp.chosen_inline_result):
        observer.middleware(account)
    dp.include_router(build_router())

    @dp.errors()
    async def on_error(event: ErrorEvent) -> None:
        update = event.update
        source = update.message or update.callback_query
        user = source.from_user if source else None
        if isinstance(event.exception, LimitReached):
            text = f"⛔ {event.exception}"
        elif isinstance(event.exception, UnauthorizedError):
            # Вход отозвали уже после подключения: забываем клиент, при следующем запросе бот всё объяснит.
            if user is not None:
                await dp["accounts"].reset(user.id)
            text = REVOKED
        elif is_busy(event.exception):
            log.info("Запрос к Яндексу не дождался очереди: %r", event.exception)
            text = f"⏳ {YANDEX_BUSY}"
        elif is_network_error(event.exception):
            # Яндекс (или сеть) не ответил — это не баг бота: без трассировки и без «кода ошибки».
            log.warning("Нет связи при обработке апдейта: %r", event.exception)
            text = f"📡 {YANDEX_UNREACHABLE}"
        elif isinstance(event.exception, YandexMusicError):
            log.warning("Ошибка Яндекс Музыки при обработке апдейта: %r", event.exception)
            text = f"⚠️ Яндекс Музыка ответила ошибкой: {html.escape(str(event.exception)[:200])}. Попробуйте ещё раз."
        elif isinstance(event.exception, YtmAuthError):
            if user is not None and "ytm_accounts" in dp:
                await dp["ytm_accounts"].reset(user.id)
            text = "⚠️ YouTube Music отклонил вход — подключите аккаунт заново: /login"
        elif isinstance(event.exception, (YtmNotReady, YtmError)):
            log.warning("Ошибка YouTube Music при обработке апдейта: %r", event.exception)
            text = f"⚠️ {html.escape(str(event.exception)[:200])}"
        else:
            # Подробности — только в лог: бот открыт всем, внутренности сервера им ни к чему. Код поможет найти запись.
            ref = secrets.token_hex(3)
            log.error("Ошибка при обработке апдейта [%s]", ref, exc_info=event.exception)
            text = f"⚠️ Что-то пошло не так (код <code>{ref}</code>). Попробуйте ещё раз."
        try:
            if update.message:
                await update.message.answer(text)
            elif update.callback_query:
                await update.callback_query.answer("⚠️ Ошибка, подробности в чате")
                if update.callback_query.message:
                    await update.callback_query.message.answer(text)
        except Exception:
            log.exception("Не удалось сообщить об ошибке пользователю")

    return dp


async def start_web(config: Config, bot: Bot, accounts: Accounts, store: Storage,
                    sender: TrackSender, placer: TopPlacer, admin: Admin, listening: Listening,
                    shared: SharedPlaylists, ytm_accounts: YtmAccounts | None = None) -> web.AppRunner:
    app = create_app(config, bot, accounts, store, sender, placer, admin, listening, shared, ytm_accounts=ytm_accounts)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, config.web_host, config.web_port).start()
    log.info("Мини-приложение слушает http://%s:%s (публичный адрес: %s)",
             config.web_host, config.web_port, config.webapp_url or "WEBAPP_URL не задан")
    return runner


async def setup_menu_button(bot: Bot, config: Config) -> None:
    if config.webapp_url:
        button = MenuButtonWebApp(text="Медиатека", web_app=WebAppInfo(url=config.webapp_url))
        await bot.set_chat_menu_button(menu_button=button)
    else:
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())


async def setup_admin_commands(bot: Bot, admin: Admin) -> None:
    for admin_id in admin.all_admin_ids():
        try:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id))
        except TelegramAPIError as e:  # админ ещё не писал боту
            log.info("Не удалось показать админ-команды %s: %s. Напишите боту /start", admin_id, e)


async def setup_description(bot: Bot) -> None:
    try:
        if not (await bot.get_my_description()).description:
            await bot.set_my_description(DESCRIPTION)
        if not (await bot.get_my_short_description()).short_description:
            await bot.set_my_short_description(SHORT_DESCRIPTION)
    except TelegramAPIError as e:
        log.warning("Не удалось задать описание бота: %s", e)


async def check_telegram(bot: Bot) -> User:
    """Проверяет токен и связь с Telegram; при проблеме завершает программу с понятным объяснением."""
    try:
        me = await bot.get_me()
        # Если у бота когда-то был включён webhook, Telegram не отдаёт сообщения через polling — снимаем его.
        await bot.delete_webhook()
        return me
    except TelegramUnauthorizedError:
        await bot.session.close()
        sys.exit("Telegram отклонил BOT_TOKEN: скопируйте токен из @BotFather заново (в .env, строка BOT_TOKEN=)")
    except TelegramNetworkError as e:
        await bot.session.close()
        sys.exit(
            f"Не удалось связаться с Telegram (api.telegram.org): {e}\n"
            "Проверьте на сервере: curl -m 15 -sS -o /dev/null -w '%{http_code}\\n' https://api.telegram.org\n"
            "Ответ 302 — Telegram доступен, попробуйте DOCKER_MTU=1400 в .env. Таймаут — провайдер не пускает "
            "к Telegram: нужен TELEGRAM_PROXY или другой сервер. Подробно: docs/GUIDE.md, «Бот совсем не отвечает»."
        )


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = load_config()
    except ConfigError as e:
        sys.exit(f"Ошибка настройки: {e}")
    os.umask(0o077)  # база с токенами пользователей — только для владельца сервера
    net.configure(config.yandex_proxy)  # до первого соединения с Яндексом
    net.guard.configure(config.yandex_rps)
    if not ffmpeg_available():
        log.warning("ffmpeg не найден: не-MP3 файлы будут загружаться без конвертации")

    # Сначала Telegram: без него бот бесполезен, и о проблеме надо сказать сразу и понятно.
    try:
        bot = build_bot(config)
    except TokenValidationError:
        sys.exit("BOT_TOKEN выглядит неправильно: он должен быть вида 123456789:AAH... (скопируйте из @BotFather)")
    me = await check_telegram(bot)
    log.info("Бот @%s запущен — пишите ему в Telegram: https://t.me/%s", me.username, me.username)

    # Аккаунты Яндекса у каждого свои: человек подключает его сам (/login или в приложении).
    try:
        cipher = TokenCipher.load(config.data_dir, config.encryption_key)
    except ValueError as e:
        sys.exit(f"Ошибка настройки: {e}")
    store = Storage(config.data_dir / "bot.db", cipher)
    accounts = Accounts(store, max_bitrate=config.max_bitrate)
    ytm_accounts = YtmAccounts(
        store,
        client_id=config.ytm_client_id,
        client_secret=config.ytm_client_secret,
        proxy=config.ytm_proxy,
        pot_url=config.ytm_pot_url,
        max_bitrate=config.max_bitrate,
    )
    if imported := accounts.import_legacy_token(config.legacy_ym_token, config.legacy_users):
        log.info("Токен из YANDEX_MUSIC_TOKEN привязан к пользователям %s. Переменные YANDEX_MUSIC_TOKEN и "
                 "ALLOWED_USERS больше не нужны — их можно убрать из .env.", ", ".join(map(str, imported)))
    log.info("Подключённых аккаунтов: Яндекс %s, YouTube Music %s", store.account_count(), store.ytm_account_count())

    placer = TopPlacer()  # общий для бота и приложения: загрузки встают в начало плейлиста
    admin = Admin(config, store, accounts, bot)  # один на бота и приложение: настройки, рассылка, журнал
    net.guard.on_trip = admin.yandex_slowed  # Яндекс начал отказывать — бот сбавил темп и говорит владельцам
    logging.getLogger().addHandler(admin.errors)
    admin.bot_username, admin.inline_enabled = me.username, bool(me.supports_inline_queries)
    if not config.admin_ids:
        log.info("ADMIN_IDS не задан — админ-панель выключена. Свой Telegram ID можно узнать у @userinfobot")
    if not me.supports_inline_queries:
        log.info("Инлайн-режим выключен: включите его в @BotFather (/setinline и /setinlinefeedback)")
    listening = Listening(store, accounts, admin, bot, config)  # статистика прослушиваний: сбор и итоги
    listening.live = LiveTracker(store, accounts, admin, listening)  # каждое прослушивание вживую (Ynison)
    shared = SharedPlaylists(store, accounts, bot)  # общие плейлисты: бот держит плейлисты участников одинаковыми
    dp = build_dispatcher(config, bot, accounts, store, placer, admin, listening, shared, ytm_accounts)
    runner = await start_web(config, bot, accounts, store, dp["sender"], placer, admin, listening, shared, ytm_accounts)
    listening.start()
    listening.live.start()
    shared.start()
    try:
        await bot.set_my_commands(COMMANDS)
        await setup_admin_commands(bot, admin)
        await setup_menu_button(bot, config)
        await setup_description(bot)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await shared.close()
        await listening.live.close()
        await listening.close()
        await runner.cleanup()
        await placer.close()
        await accounts.close()
        await ytm_accounts.close()
        await close_api_session()
        store.close()
        await bot.session.close()
