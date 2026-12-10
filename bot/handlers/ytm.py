"""Режим YouTube Music в Telegram-боте и переключение режимов (/mode)."""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import math
from typing import Any

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.admin import Admin
from bot.audio import TrackMeta, is_audio_filename, parse_caption, prepare_for_upload
from bot.callbacks import MenuCb, ModeCb, NoopCb, SettingsCb, YtmAuthCb, YtmPlCb, YtmTrackCb, YtmViewCb
from bot.config import Config
from bot.errors import spawn
from bot.keyboards import app_button, fmt_duration, short, tracks_word, ytm_main_menu, ytm_track_actions
from bot.links import parse_ytm_link
from bot.middlewares import ModeFilter
from bot.sender import TrackSender, TrackTooLargeError
from bot.settings import QUALITY_LABELS, available_qualities, get_quality, set_quality
from bot.states import YtmLogin, YtmNewPlaylist
from bot.storage import Storage
from bot.ytm import (
    YouTubeMusic,
    YtmAuthError,
    YtmError,
    YtmPlaylist,
    YtmTrack,
    YtmUnavailableError,
    YtmUploadNotSupportedError,
)
from bot.ytm_accounts import YtmAccounts, YtmLoginError, YtmOAuthSession

log = logging.getLogger(__name__)

router = Router(name="ytm")
PUBLIC = {"public": True}
PER_PAGE = 8

_waiters: set[asyncio.Task] = set()
# Короткие ключи (10 символов) для длинных playlistId/browseId YouTube (лимит callback_data = 64 байта).
_refs: dict[str, str] = {}
_search_cache: dict[str, tuple[str, list[YtmTrack]]] = {}


def _ref_key(full_id: str) -> str:
    if len(full_id) <= 12:
        return full_id
    key = hashlib.sha1(full_id.encode()).hexdigest()[:10]
    _refs[key] = full_id
    if len(_refs) > 4000:
        for old in list(_refs)[:1000]:
            _refs.pop(old, None)
    return key


def _resolve_ref(ref: str) -> str:
    return _refs.get(ref, ref)


_YTM = ModeFilter("ytm")


async def _safe_edit(message: Message, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest:
        pass


# ---------- переключение режимов (/mode) ----------

def mode_view(
    store: Storage, user_id: int, ym_connected: bool, ytm_connected: bool,
) -> tuple[str, InlineKeyboardMarkup]:
    current = store.get_mode(user_id)
    ym_mark = "✅ " if current == "ym" else ""
    ytm_mark = "✅ " if current == "ytm" else ""
    ym_state = "подключён" if ym_connected else "не подключён"
    ytm_state = "подключён" if ytm_connected else "не подключён"
    text = (
        "🔄 <b>Режим работы бота</b>\n\n"
        f"• <b>Яндекс Музыка</b> — {ym_state}{' (активен)' if current == 'ym' else ''}\n"
        f"• <b>YouTube Music</b> — {ytm_state}{' (активен)' if current == 'ytm' else ''}\n\n"
        "Выберите сервис, с которым сейчас работаем (в «Медиатеке» режим переключается так же):"
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{ym_mark}🎵 Яндекс Музыка", callback_data=ModeCb(target="ym").pack())],
        [InlineKeyboardButton(text=f"{ytm_mark}▶️ YouTube Music", callback_data=ModeCb(target="ytm").pack())],
    ])
    return text, markup


@router.message(Command("mode"), flags=PUBLIC)
async def cmd_mode(message: Message, store: Storage, accounts: Any, ytm_accounts: YtmAccounts) -> None:
    uid = message.from_user.id
    text, markup = mode_view(store, uid, accounts.is_connected(uid), ytm_accounts.is_connected(uid))
    await message.answer(text, reply_markup=markup)


@router.callback_query(ModeCb.filter(F.target == "menu"), flags=PUBLIC)
async def on_mode_menu(call: CallbackQuery, store: Storage, accounts: Any, ytm_accounts: YtmAccounts) -> None:
    await call.answer()
    uid = call.from_user.id
    text, markup = mode_view(store, uid, accounts.is_connected(uid), ytm_accounts.is_connected(uid))
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(ModeCb.filter(F.target.in_({"ym", "ytm"})), flags=PUBLIC)
async def on_mode_switch(
    call: CallbackQuery,
    callback_data: ModeCb,
    state: FSMContext,
    store: Storage,
    config: Config,
    accounts: Any,
    ytm_accounts: YtmAccounts,
) -> None:
    await state.clear()
    uid = call.from_user.id
    target = callback_data.target
    store.set_mode(uid, target)
    label = "YouTube Music" if target == "ytm" else "Яндекс Музыка"
    await call.answer(f"Режим: {label}")
    if target == "ytm":
        ytm = ytm_accounts.client(uid)
        if ytm is not None:
            text, markup = ytm_home(ytm, config)
            await _safe_edit(call.message, f"✅ Включён режим <b>YouTube Music</b>.\n\n{text}", markup)
        else:
            text, markup = ytm_login_menu(ytm_accounts)
            await _safe_edit(call.message, f"✅ Включён режим <b>YouTube Music</b>.\n\n{text}", markup)
    else:
        from bot.handlers.common import home, welcome

        ym = accounts.client(uid)
        if ym is not None and ym.login:
            text, markup = home(ym, config)
            await _safe_edit(call.message, f"✅ Включён режим <b>Яндекс Музыка</b>.\n\n{text}", markup)
        else:
            text, markup = welcome(call.from_user, config)
            await _safe_edit(call.message, f"✅ Включён режим <b>Яндекс Музыка</b>.\n\n{text}", markup)


# ---------- авторизация YouTube Music (OAuth + Browser) ----------

def ytm_home(ytm: YouTubeMusic, config: Config) -> tuple[str, InlineKeyboardMarkup]:
    name = html.escape(ytm.account_name or "YouTube Music")
    mode_tag = "браузер (доступна загрузка треков)" if ytm.can_upload else "OAuth (без загрузки своих треков)"
    text = (
        f"▶️ <b>{name}</b> · {mode_tag}\n\n"
        "• Напишите название трека или пришлите ссылку с YouTube Music — найду и скачаю.\n"
        "• Пришлите аудиофайл — загружу в раздел «Загрузки» YouTube Music.\n"
        "• Всё остальное — в медиатеке 👇"
    )
    return text, ytm_main_menu(config.webapp_url)


def ytm_login_menu(ytm_accounts: YtmAccounts) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    if ytm_accounts.oauth_available:
        rows.append([
            InlineKeyboardButton(text="🔑 Войти по коду (OAuth)", callback_data=YtmAuthCb(action="oauth").pack()),
        ])
    rows.append([
        InlineKeyboardButton(
            text="🌐 Войти через браузер (для загрузки треков)",
            callback_data=YtmAuthCb(action="browser").pack(),
        ),
    ])
    rows.append([
        InlineKeyboardButton(text="🎵 Переключиться на Яндекс Музыку", callback_data=ModeCb(target="ym").pack()),
    ])
    oauth_hint = (
        "• <b>По коду (OAuth)</b> — быстро с телефона; работают медиатека, поиск, "
        "лайки, плейлисты, плеер и скачивание.\n"
        if ytm_accounts.oauth_available
        else "• <i>Вход по коду (OAuth) сейчас не настроен на сервере (нужны YTM_CLIENT_ID / YTM_CLIENT_SECRET).</i>\n"
    )
    text = (
        "🔑 <b>Подключение YouTube Music</b>\n\n"
        f"{oauth_hint}"
        "• <b>Через браузер (cookie)</b> — открывает всё, включая <b>загрузку своих треков</b> в YouTube Music."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _finish_ytm_oauth(message: Message, session: YtmOAuthSession, config: Config) -> None:
    try:
        ytm = await session.wait()
    except YtmLoginError as e:
        await _safe_edit(
            message,
            f"😕 {html.escape(str(e))}",
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔁 Попробовать ещё раз", callback_data=YtmAuthCb(action="oauth").pack()),
            ]]),
        )
        return
    except asyncio.CancelledError:
        if session.status == "cancelled":
            await _safe_edit(message, "Вход в YouTube Music отменён.")
            return
        raise
    text, markup = ytm_home(ytm, config)
    await _safe_edit(message, "✅ <b>YouTube Music подключён!</b>\n\n" + text, markup)


@router.callback_query(YtmAuthCb.filter(F.action == "menu"), flags=PUBLIC)
async def on_ytm_auth_menu(call: CallbackQuery, ytm_accounts: YtmAccounts) -> None:
    await call.answer()
    text, markup = ytm_login_menu(ytm_accounts)
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(YtmAuthCb.filter(F.action == "oauth"), flags=PUBLIC)
async def on_ytm_oauth(call: CallbackQuery, ytm_accounts: YtmAccounts, config: Config) -> None:
    await call.answer()
    uid = call.from_user.id
    try:
        session = await ytm_accounts.start_oauth_login(uid)
    except YtmLoginError as e:
        await call.message.answer(f"😕 {html.escape(str(e))}")
        return
    text = (
        "🔑 <b>Вход в YouTube Music по коду</b>\n\n"
        f"1. Откройте страницу Google — кнопка ниже ({html.escape(session.url.removeprefix('https://'))})\n"
        f"2. Введите код: <code>{html.escape(session.code)}</code>\n"
        "3. Подтвердите вход своим аккаунтом Google\n\n"
        f"Я сам пойму, что всё готово. Код действует {max(1, session.expires_in // 60)} мин."
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🌐 Открыть страницу Google", url=session.url)],
        [InlineKeyboardButton(text="✖️ Отмена", callback_data=YtmAuthCb(action="cancel").pack())],
    ])
    sent = await call.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
    spawn(_finish_ytm_oauth(sent, session, config), f"ytm oauth {uid}", _waiters)


@router.callback_query(YtmAuthCb.filter(F.action == "browser"), flags=PUBLIC)
async def on_ytm_browser_prompt(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(YtmLogin.browser_headers)
    text = (
        "🌐 <b>Вход в YouTube Music через браузер</b>\n\n"
        "1. Откройте <b>music.youtube.com</b> на ПК и войдите в аккаунт.\n"
        "2. Откройте DevTools (<code>F12</code>) → вкладка <b>Network</b> → фильтр <code>browse</code>.\n"
        "3. Нажмите на любой запрос <code>browse</code> правой кнопкой → <b>Copy → Copy as cURL</b> "
        "(или скопируйте блок <b>Request Headers</b>).\n"
        "4. Пришлите скопированный текст следующим сообщением.\n\n"
        "Я удалю ваше сообщение после сохранения, а куки зашифрую в базе. Для отмены — /cancel."
    )
    await call.message.answer(text)


@router.message(YtmLogin.browser_headers, F.text, flags=PUBLIC)
async def on_ytm_browser_headers(
    message: Message,
    state: FSMContext,
    store: Storage,
    ytm_accounts: YtmAccounts,
    config: Config,
) -> None:
    raw = message.text or ""
    # Удаляем сообщение с куками из чата, чтобы не светились в истории
    try:
        await message.delete()
    except TelegramBadRequest:
        pass
    status = await message.answer("⏳ Проверяю вход в YouTube Music…")
    try:
        ytm = await ytm_accounts.login_browser(message.from_user.id, raw)
    except YtmLoginError as e:
        await _safe_edit(status, f"😕 {html.escape(str(e))}\n\nПопробуйте прислать ещё раз или /cancel.")
        return
    await state.clear()
    store.set_mode(message.from_user.id, "ytm")
    text, markup = ytm_home(ytm, config)
    await _safe_edit(status, "✅ <b>YouTube Music подключён (через браузер)!</b>\n\n" + text, markup)


@router.callback_query(YtmAuthCb.filter(F.action == "cancel"), flags=PUBLIC)
async def on_ytm_oauth_cancel(call: CallbackQuery, ytm_accounts: YtmAccounts) -> None:
    ytm_accounts.cancel_login(call.from_user.id)
    await call.answer("Вход отменён")
    await _safe_edit(call.message, "Вход в YouTube Music отменён.")


@router.callback_query(YtmAuthCb.filter(F.action == "logout_ok"), flags=PUBLIC)
async def on_ytm_logout_ok(call: CallbackQuery, ytm_accounts: YtmAccounts) -> None:
    await ytm_accounts.logout(call.from_user.id)
    await call.answer("Аккаунт отключён")
    await _safe_edit(call.message, "✅ Аккаунт YouTube Music отключён, бот забыл ваш вход.\nПодключить снова — /login")


@router.callback_query(YtmAuthCb.filter(F.action == "logout_no"), flags=PUBLIC)
async def on_ytm_logout_no(call: CallbackQuery) -> None:
    await call.answer()
    await _safe_edit(call.message, "Ок, YouTube Music остаётся подключённым.")


# ---------- команды в режиме YouTube Music ----------

@router.message(CommandStart(), _YTM, flags=PUBLIC)
@router.message(Command("menu"), _YTM, flags=PUBLIC)
async def ytm_start(
    message: Message,
    state: FSMContext,
    config: Config,
    ytm: YouTubeMusic | None,
    ytm_accounts: YtmAccounts,
) -> None:
    await state.clear()
    if ytm is not None:
        text, markup = ytm_home(ytm, config)
    else:
        text, markup = ytm_login_menu(ytm_accounts)
    await message.answer(text, reply_markup=markup)


@router.message(Command("login"), _YTM, flags=PUBLIC)
async def ytm_cmd_login(message: Message, ytm_accounts: YtmAccounts) -> None:
    text, markup = ytm_login_menu(ytm_accounts)
    await message.answer(text, reply_markup=markup)


@router.callback_query(MenuCb.filter(F.action == "login"), _YTM, flags=PUBLIC)
async def ytm_on_login(call: CallbackQuery, ytm_accounts: YtmAccounts) -> None:
    await call.answer()
    text, markup = ytm_login_menu(ytm_accounts)
    await call.message.answer(text, reply_markup=markup)


@router.message(Command("logout"), _YTM, flags=PUBLIC)
async def ytm_cmd_logout(message: Message, ytm: YouTubeMusic | None) -> None:
    if ytm is None:
        await message.answer("YouTube Music и так не подключён. Подключить: /login")
        return
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚪 Да, отключить", callback_data=YtmAuthCb(action="logout_ok").pack()),
        InlineKeyboardButton(text="Отмена", callback_data=YtmAuthCb(action="logout_no").pack()),
    ]])
    await message.answer(
        f"🚪 Отключить аккаунт YouTube Music <b>{html.escape(ytm.account_name or '')}</b>?",
        reply_markup=markup,
    )


@router.callback_query(MenuCb.filter(F.action == "logout"), _YTM, flags=PUBLIC)
async def ytm_on_logout(call: CallbackQuery, ytm: YouTubeMusic | None) -> None:
    await call.answer()
    if ytm is None:
        await call.message.answer("YouTube Music и так не подключён. Подключить: /login")
        return
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🚪 Да, отключить", callback_data=YtmAuthCb(action="logout_ok").pack()),
        InlineKeyboardButton(text="Отмена", callback_data=YtmAuthCb(action="logout_no").pack()),
    ]])
    await call.message.answer(
        f"🚪 Отключить аккаунт YouTube Music <b>{html.escape(ytm.account_name or '')}</b>?",
        reply_markup=markup,
    )


def _ytm_only_ym_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎵 Переключиться на Яндекс Музыку", callback_data=ModeCb(target="ym").pack()),
    ]])


@router.message(Command("stats"), _YTM, flags=PUBLIC)
@router.message(Command("merge"), _YTM, flags=PUBLIC)
@router.message(Command("shared"), _YTM, flags=PUBLIC)
async def ytm_ym_only_cmd(message: Message) -> None:
    await message.answer(
        "ℹ️ Эта функция пока доступна только в режиме <b>Яндекс Музыки</b>.\nПереключить режим: /mode",
        reply_markup=_ytm_only_ym_markup(),
    )


@router.callback_query(MenuCb.filter(F.action == "stats"), _YTM, flags=PUBLIC)
async def ytm_ym_only_stats(call: CallbackQuery) -> None:
    await call.answer()
    await call.message.answer(
        "📊 Статистика прослушиваний сейчас работает только в режиме <b>Яндекс Музыки</b>.\nПереключить: /mode",
        reply_markup=_ytm_only_ym_markup(),
    )


@router.message(Command("target"), _YTM)
async def ytm_cmd_target(message: Message) -> None:
    await message.answer(
        "⬆️ В YouTube Music загруженные вами файлы всегда попадают в раздел <b>«Загруженные треки»</b> "
        "(открывается в «Медиатеке»)."
    )


@router.callback_query(MenuCb.filter(F.action == "target"), _YTM)
async def ytm_menu_target(call: CallbackQuery) -> None:
    await call.answer()
    await call.message.answer(
        "⬆️ В YouTube Music загруженные вами файлы всегда попадают в раздел <b>«Загруженные треки»</b> "
        "(открывается в «Медиатеке»)."
    )


def _ytm_settings_view(
    ytm: YouTubeMusic, store: Storage, config: Config, user_id: int,
) -> tuple[str, InlineKeyboardMarkup]:
    quality = get_quality(store, config, user_id, "download")
    auth_label = "браузер (cookie, загрузка треков включена)" if ytm.can_upload else "OAuth (без загрузки треков)"
    text = (
        "⚙️ <b>Настройки · YouTube Music</b>\n\n"
        f"👤 Аккаунт: <b>{html.escape(ytm.account_name or 'YouTube Music')}</b>\n"
        f"🔐 Вход: {auth_label}\n\n"
        f"⬇️ Качество скачивания MP3: <b>{quality} kbps</b> ({QUALITY_LABELS.get(quality, '')})"
    )
    rows = [[
        InlineKeyboardButton(
            text=f"✅ {q}" if q == quality else str(q),
            callback_data=SettingsCb(kind="download", value=q).pack(),
        )
        for q in available_qualities(config)
    ]]
    if button := app_button(config.webapp_url, "🎨 Открыть медиатеку"):
        rows.append([button])
    rows.append([
        InlineKeyboardButton(text="🔁 Сменить способ входа", callback_data=YtmAuthCb(action="menu").pack()),
        InlineKeyboardButton(text="🚪 Отключить", callback_data=YtmAuthCb(action="logout_ok").pack()),
    ])
    rows.append([InlineKeyboardButton(text="🔄 Сменить режим (ЯМ / YTM)", callback_data=ModeCb(target="menu").pack())])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("settings"), _YTM)
async def ytm_cmd_settings(message: Message, ytm: YouTubeMusic, store: Storage, config: Config) -> None:
    text, markup = _ytm_settings_view(ytm, store, config, message.from_user.id)
    await message.answer(text, reply_markup=markup)


@router.callback_query(MenuCb.filter(F.action == "account"), _YTM)
async def ytm_on_account(call: CallbackQuery, ytm: YouTubeMusic, store: Storage, config: Config) -> None:
    await call.answer()
    text, markup = _ytm_settings_view(ytm, store, config, call.from_user.id)
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(SettingsCb.filter(), _YTM)
async def ytm_on_setting(
    call: CallbackQuery,
    callback_data: SettingsCb,
    ytm: YouTubeMusic,
    store: Storage,
    config: Config,
) -> None:
    try:
        value = set_quality(store, config, call.from_user.id, callback_data.kind, callback_data.value)
    except ValueError as e:
        await call.answer(str(e), show_alert=True)
        return
    await call.answer(f"Качество: {value} kbps")
    text, markup = _ytm_settings_view(ytm, store, config, call.from_user.id)
    await _safe_edit(call.message, text, markup)


# ---------- медиатека, списки, плейлисты ----------

def _render_tracks_page(
    title: str,
    tracks: list[YtmTrack],
    src: str,
    ref: str,
    page: int,
    *,
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    total = len(tracks)
    pages = max(1, math.ceil(total / PER_PAGE))
    page = max(0, min(page, pages - 1))
    chunk = tracks[page * PER_PAGE : (page + 1) * PER_PAGE]
    header = f"▶️ <b>{html.escape(title)}</b> · {tracks_word(total)}"
    if not chunk:
        return header + "\n\nПусто.", InlineKeyboardMarkup(inline_keyboard=extra_rows or [])

    rows: list[list[InlineKeyboardButton]] = []
    for t in chunk:
        dur = fmt_duration(t.duration_ms)
        label = short(f"{t.artists_text} — {t.title}", 48)
        if dur:
            label = f"{label} ({dur})"
        rows.append([InlineKeyboardButton(text=f"⬇️ {label}", callback_data=YtmTrackCb(action="dl", track=t.id).pack())])

    if pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=YtmViewCb(src=src, ref=ref, page=page - 1).pack()))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=NoopCb().pack()))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=YtmViewCb(src=src, ref=ref, page=page + 1).pack()))
        rows.append(nav)
    if extra_rows:
        rows.extend(extra_rows)
    return header, InlineKeyboardMarkup(inline_keyboard=rows)


async def _load_ytm_source(
    ytm: YouTubeMusic, src: str, ref: str,
) -> tuple[str, list[YtmTrack], list[list[InlineKeyboardButton]]]:
    full_id = _resolve_ref(ref)
    if src == "likes":
        return "Мне нравится (YouTube Music)", await ytm.liked_tracks(), []
    if src == "uploads":
        return "Загруженные треки (YouTube Music)", await ytm.uploaded_tracks(), []
    if src == "pl":
        pl, tracks = await ytm.playlist_tracks(full_id)
        del_cb = YtmPlCb(action="delete", ref=ref).pack()
        extra = [[InlineKeyboardButton(text="🗑 Удалить плейлист", callback_data=del_cb)]]
        return pl.title, tracks, extra
    if src == "alb":
        alb, tracks = await ytm.album_tracks(full_id)
        return f"{alb.artists} — {alb.title}" if alb.artists else alb.title, tracks, []
    if src == "art":
        art, tracks = await ytm.artist_tracks(full_id)
        return art.name, tracks, []
    if src == "search":
        cached = _search_cache.get(ref)
        if cached is not None:
            q, tracks = cached
            return f"Поиск: {q}", tracks, []
        raise YtmError("Результаты поиска устарели — отправьте запрос заново")
    raise YtmError("Неизвестный источник")


@router.message(Command("likes"), _YTM)
async def ytm_cmd_likes(message: Message, ytm: YouTubeMusic) -> None:
    title, tracks, extra = await _load_ytm_source(ytm, "likes", "")
    text, markup = _render_tracks_page(title, tracks, "likes", "", 0, extra_rows=extra)
    await message.answer(text, reply_markup=markup)


@router.callback_query(MenuCb.filter(F.action == "likes"), _YTM)
async def ytm_menu_likes(call: CallbackQuery, ytm: YouTubeMusic) -> None:
    await call.answer()
    title, tracks, extra = await _load_ytm_source(ytm, "likes", "")
    text, markup = _render_tracks_page(title, tracks, "likes", "", 0, extra_rows=extra)
    await call.message.answer(text, reply_markup=markup)


async def _playlists_markup(ytm: YouTubeMusic) -> tuple[str, InlineKeyboardMarkup]:
    pls: list[YtmPlaylist] = await ytm.playlists()
    rows: list[list[InlineKeyboardButton]] = []
    if ytm.can_upload:
        rows.append([
            InlineKeyboardButton(text="☁️ Загруженные треки", callback_data=YtmViewCb(src="uploads", page=0).pack()),
        ])
    for pl in pls[:30]:
        rk = _ref_key(pl.id)
        cnt = f" ({pl.count})" if pl.count else ""
        rows.append([
            InlineKeyboardButton(
                text=f"📃 {short(pl.title, 45)}{cnt}",
                callback_data=YtmPlCb(action="open", ref=rk).pack(),
            ),
        ])
    rows.append([InlineKeyboardButton(text="➕ Новый плейлист", callback_data=YtmPlCb(action="new").pack())])
    text = f"📃 <b>Плейлисты YouTube Music</b> ({len(pls)})"
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("playlists"), _YTM)
async def ytm_cmd_playlists(message: Message, ytm: YouTubeMusic) -> None:
    text, markup = await _playlists_markup(ytm)
    await message.answer(text, reply_markup=markup)


@router.callback_query(MenuCb.filter(F.action == "playlists"), _YTM)
async def ytm_menu_playlists(call: CallbackQuery, ytm: YouTubeMusic) -> None:
    await call.answer()
    text, markup = await _playlists_markup(ytm)
    await call.message.answer(text, reply_markup=markup)


@router.message(Command("newplaylist"), _YTM)
async def ytm_cmd_newplaylist(message: Message, command: CommandObject, state: FSMContext, ytm: YouTubeMusic) -> None:
    title = (command.args or "").strip()
    if not title:
        await state.set_state(YtmNewPlaylist.name)
        await message.answer("Напишите название нового плейлиста в YouTube Music (или /cancel):")
        return
    pl = await ytm.create_playlist(title)
    await message.answer(f"✅ Плейлист <b>{html.escape(pl.title)}</b> создан в YouTube Music.")


@router.callback_query(YtmPlCb.filter(F.action == "new"), _YTM)
async def ytm_btn_newplaylist(call: CallbackQuery, state: FSMContext) -> None:
    await call.answer()
    await state.set_state(YtmNewPlaylist.name)
    await call.message.answer("Напишите название нового плейлиста в YouTube Music (или /cancel):")


@router.message(YtmNewPlaylist.name, F.text, _YTM)
async def ytm_create_playlist_name(message: Message, state: FSMContext, ytm: YouTubeMusic) -> None:
    title = (message.text or "").strip()
    if not title:
        await message.answer("Название не может быть пустым.")
        return
    await state.clear()
    pl = await ytm.create_playlist(title)
    await message.answer(f"✅ Плейлист <b>{html.escape(pl.title)}</b> создан в YouTube Music.")


@router.callback_query(YtmPlCb.filter(F.action == "open"), _YTM)
async def ytm_open_playlist(call: CallbackQuery, callback_data: YtmPlCb, ytm: YouTubeMusic) -> None:
    await call.answer()
    title, tracks, extra = await _load_ytm_source(ytm, "pl", callback_data.ref)
    text, markup = _render_tracks_page(title, tracks, "pl", callback_data.ref, 0, extra_rows=extra)
    await call.message.answer(text, reply_markup=markup)


@router.callback_query(YtmViewCb.filter(), _YTM)
async def ytm_view_page(call: CallbackQuery, callback_data: YtmViewCb, ytm: YouTubeMusic) -> None:
    await call.answer()
    title, tracks, extra = await _load_ytm_source(ytm, callback_data.src, callback_data.ref)
    text, markup = _render_tracks_page(
        title, tracks, callback_data.src, callback_data.ref, callback_data.page, extra_rows=extra,
    )
    await _safe_edit(call.message, text, markup)


@router.callback_query(YtmPlCb.filter(F.action == "delete"), _YTM)
async def ytm_delete_pl_ask(call: CallbackQuery, callback_data: YtmPlCb) -> None:
    await call.answer()
    del_ok = YtmPlCb(action="delete_ok", ref=callback_data.ref).pack()
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Да, удалить", callback_data=del_ok),
        InlineKeyboardButton(text="Отмена", callback_data=NoopCb().pack()),
    ]])
    await call.message.answer("Удалить этот плейлист из YouTube Music?", reply_markup=markup)


@router.callback_query(YtmPlCb.filter(F.action == "delete_ok"), _YTM)
async def ytm_delete_pl_ok(call: CallbackQuery, callback_data: YtmPlCb, ytm: YouTubeMusic) -> None:
    await ytm.delete_playlist(_resolve_ref(callback_data.ref))
    await call.answer("Плейлист удалён")
    await _safe_edit(call.message, "✅ Плейлист удалён из YouTube Music.")


# ---------- действия с треком (скачать, лайк, добавить в плейлист) ----------

@router.callback_query(YtmTrackCb.filter(F.action == "dl"), _YTM)
async def ytm_dl_track(call: CallbackQuery, callback_data: YtmTrackCb, ytm: YouTubeMusic, sender: TrackSender) -> None:
    await call.answer("Скачиваю…")
    track = await ytm.get_track(callback_data.track)
    if track is None:
        await call.message.answer("😕 Трек не найден в YouTube Music")
        return
    status = await call.message.answer(f"⏳ Скачиваю «{html.escape(track.title)}»…")
    try:
        await sender.send_ytm(call.message.chat.id, track, ytm, user_id=call.from_user.id)
    except (YtmUnavailableError, YtmError, TrackTooLargeError) as e:
        await call.message.answer(f"⚠️ {html.escape(str(e))}")
    finally:
        try:
            await status.delete()
        except TelegramBadRequest:
            pass


@router.callback_query(YtmTrackCb.filter(F.action.in_({"like", "unlike"})), _YTM)
async def ytm_like_toggle(call: CallbackQuery, callback_data: YtmTrackCb, ytm: YouTubeMusic) -> None:
    liked = callback_data.action == "like"
    if liked:
        await ytm.like_track(callback_data.track)
        await call.answer("❤️ Добавлено в любимые")
    else:
        await ytm.unlike_track(callback_data.track)
        await call.answer("💔 Убрано из любимых")
    try:
        await call.message.edit_reply_markup(reply_markup=ytm_track_actions(callback_data.track, liked=liked))
    except TelegramBadRequest:
        pass


@router.callback_query(YtmTrackCb.filter(F.action == "add"), _YTM)
async def ytm_add_to_pl_pick(call: CallbackQuery, callback_data: YtmTrackCb, ytm: YouTubeMusic) -> None:
    await call.answer()
    pls = await ytm.playlists()
    if not pls:
        await call.message.answer("У вас пока нет плейлистов в YouTube Music. Создайте: /newplaylist")
        return
    rows = [
        [InlineKeyboardButton(
            text=f"➕ {short(pl.title, 45)}",
            callback_data=YtmPlCb(action="insert", ref=_ref_key(pl.id), track=callback_data.track).pack(),
        )]
        for pl in pls[:20]
    ]
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    await call.message.answer("Выберите плейлист YouTube Music:", reply_markup=markup)


@router.callback_query(YtmPlCb.filter(F.action == "insert"), _YTM)
async def ytm_insert_track(call: CallbackQuery, callback_data: YtmPlCb, ytm: YouTubeMusic) -> None:
    await ytm.add_to_playlist(_resolve_ref(callback_data.ref), [callback_data.track])
    await call.answer("✅ Добавлено в плейлист")
    await _safe_edit(call.message, "✅ Трек добавлен в плейлист YouTube Music.")


# ---------- загрузка своих аудиофайлов (UGC) в YouTube Music ----------

@router.message(F.audio | F.document, _YTM)
async def ytm_upload_audio(
    message: Message,
    bot: Bot,
    ytm: YouTubeMusic,
    config: Config,
    admin: Admin,
) -> None:
    media = message.audio or message.document
    if media is None:
        return
    file_name = getattr(media, "file_name", None) or "track.mp3"
    if message.document and not is_audio_filename(file_name):
        return
    if not ytm.can_upload:
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🌐 Войти через браузер", callback_data=YtmAuthCb(action="browser").pack()),
        ]])
        await message.answer(
            "⚠️ Загрузка своих треков в YouTube Music работает только при входе через браузер (cookie).",
            reply_markup=markup,
        )
        return
    file_size = getattr(media, "file_size", 0) or 0
    if file_size > config.max_tg_download:
        await message.answer(
            f"⚠️ Файл слишком большой для Telegram ({file_size // (1024 * 1024)} МБ). "
            "Загрузите его через «Медиатеку» (/app)."
        )
        return
    admin.check_limit(message.from_user.id, "upload")
    status = await message.answer(f"⏳ Загружаю «{html.escape(file_name)}» в YouTube Music…")
    try:
        tg_file = await bot.get_file(media.file_id)
        buf = await bot.download_file(tg_file.file_path)
        raw = buf.read()
        edit = TrackMeta()
        if parsed := parse_caption(message.caption):
            edit = TrackMeta(artist=parsed[0], title=parsed[1])
        final_name, prepared, _ = await prepare_for_upload(
            file_name,
            raw,
            edit=edit,
            fallback_artist=getattr(media, "performer", None),
            fallback_title=getattr(media, "title", None),
        )
        res = await ytm.upload_song(prepared, final_name)
        admin.count(message.from_user.id, "upload")
        if res == "duplicate":
            await _safe_edit(status, f"ℹ️ Трек «{html.escape(final_name)}» уже есть в ваших загрузках YouTube Music.")
        else:
            await _safe_edit(
                status,
                f"✅ Загружено в YouTube Music (раздел «Загрузки»): <b>{html.escape(final_name)}</b>",
            )
    except (YtmUploadNotSupportedError, YtmAuthError, YtmError) as e:
        await _safe_edit(status, f"⚠️ {html.escape(str(e))}")


# ---------- ссылки и текстовый поиск в режиме YouTube Music ----------

@router.message(StateFilter(None), F.text, ~F.text.startswith("/"), _YTM)
async def ytm_search_or_link(message: Message, ytm: YouTubeMusic, sender: TrackSender) -> None:
    text = (message.text or "").strip()
    if not text:
        return
    if link := parse_ytm_link(text):
        if link.kind == "track":
            track = await ytm.get_track(link.id)
            if track is None:
                await message.answer("😕 Трек не найден в YouTube Music")
                return
            status = await message.answer(f"⏳ Скачиваю «{html.escape(track.title)}»…")
            try:
                await sender.send_ytm(message.chat.id, track, ytm, user_id=message.from_user.id)
            except (YtmUnavailableError, YtmError, TrackTooLargeError) as e:
                await message.answer(f"⚠️ {html.escape(str(e))}")
            finally:
                try:
                    await status.delete()
                except TelegramBadRequest:
                    pass
            return
        rk = _ref_key(link.id)
        src = {"playlist": "pl", "album": "alb", "artist": "art"}[link.kind]
        title, tracks, extra = await _load_ytm_source(ytm, src, rk)
        body, markup = _render_tracks_page(title, tracks, src, rk, 0, extra_rows=extra)
        await message.answer(body, reply_markup=markup)
        return

    tracks = await ytm.search_kind(text, "track", limit=24)
    if not tracks:
        await message.answer(f"😕 По запросу «{html.escape(text)}» в YouTube Music ничего не нашлось.")
        return
    skey = hashlib.sha1(f"{message.from_user.id}:{text}".encode()).hexdigest()[:10]
    _search_cache[skey] = (text, tracks)
    if len(_search_cache) > 500:
        for old in list(_search_cache)[:100]:
            _search_cache.pop(old, None)
    body, markup = _render_tracks_page(f"Поиск: {text}", tracks, "search", skey, 0)
    await message.answer(body, reply_markup=markup)
