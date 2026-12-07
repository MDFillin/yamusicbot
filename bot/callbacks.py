"""Данные inline-кнопок (Telegram ограничивает callback_data 64 байтами)."""

from aiogram.filters.callback_data import CallbackData


class TrackCb(CallbackData, prefix="t"):
    action: str  # dl | like | unlike | add
    track: str


class ViewCb(CallbackData, prefix="v"):
    """Постраничный список треков. src: likes | pl | alb | art | pls (список плейлистов)."""

    src: str
    ref: str = ""  # pl: "<uid>.<kind>", alb/art: id
    page: int = 0


class BulkCb(CallbackData, prefix="b"):
    """Скачать весь список (альбом, плейлист, лайки, артист)."""

    src: str
    ref: str = ""


class CancelBulkCb(CallbackData, prefix="x"):
    pass


class PlaylistCb(CallbackData, prefix="p"):
    action: str  # target | untarget | delete | delete_ok | insert | new
    kind: int = 0
    track: str = ""


class UploadCb(CallbackData, prefix="u"):
    action: str  # to | pick | new | cancel
    kind: int = 0


class EditCb(CallbackData, prefix="e"):
    """Редактор данных файла из очереди загрузки (pid — номер файла в очереди)."""

    action: str  # open | title | artist | album | year | cover | nocover | done
    pid: int


class SearchCb(CallbackData, prefix="s"):
    type: str  # track | album | playlist | artist


class NoopCb(CallbackData, prefix="n"):
    pass


class SettingsCb(CallbackData, prefix="cfg"):
    """Настройки в чате: kind — download (качество скачивания), value — kbps."""

    kind: str
    value: int


class MenuCb(CallbackData, prefix="m"):
    """Меню и аккаунт.

    action: login | login_cancel | logout | logout_ok | logout_no | account | likes | playlists | target | help
    """

    action: str


class AdminCb(CallbackData, prefix="adm"):
    """Кнопки админ-панели в чате (работают только у админов — см. IsAdmin)."""

    action: str
    user: int = 0


class StatsCb(CallbackData, prefix="st"):
    """Статистика прослушиваний: kind — day | week | month | year, offset — 0 текущий период, -1 прошлый…"""

    kind: str
    offset: int = 0


class StatsSetCb(CallbackData, prefix="sts"):
    """Настройки статистики: key — on | off | delete | daily | weekly | monthly | menu."""

    key: str


class MergeCb(CallbackData, prefix="mg"):
    """Объединение плейлистов: action — to | new | src | run | cancel; kind — плейлист, ref — источник."""

    action: str
    kind: int = 0
    ref: str = ""  # likes | pl:<kind>


class SharedCb(CallbackData, prefix="sh"):
    """Общие плейлисты: action — list | open | create | create_new | create_from | sync | invite | leave | leave_ok |
    join_new | join_pick | join_to | join_no; sid — общий плейлист, kind — свой плейлист."""

    action: str
    sid: int = 0
    kind: int = 0


class ModeCb(CallbackData, prefix="md"):
    """Переключение режима: target — menu | ym | ytm."""

    target: str


class YtmAuthCb(CallbackData, prefix="ya"):
    """Вход/выход YouTube Music: action — menu | oauth | browser | cancel | logout | logout_ok | logout_no."""

    action: str


class YtmTrackCb(CallbackData, prefix="yt"):
    """Действия с треком YTM: action — dl | like | unlike | add."""

    action: str
    track: str


class YtmViewCb(CallbackData, prefix="yv"):
    """Списки YTM: src — likes | uploads | pl | alb | art; ref — короткий ключ или id."""

    src: str
    ref: str = ""
    page: int = 0


class YtmPlCb(CallbackData, prefix="yp"):
    """Действия с плейлистом YTM: action — open | insert | delete | delete_ok | new; ref — короткий ключ."""

    action: str
    ref: str = ""
    track: str = ""
