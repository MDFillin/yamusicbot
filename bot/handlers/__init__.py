from aiogram import Router

from bot.handlers import account, admin, browse, common, download, inline, merge, shared, stats, upload, ytm
from bot.middlewares import ModeFilter

_YM = ModeFilter("ym")
_guarded_routers: set[int] = set()


def _ym_only(*routers: Router) -> tuple[Router, ...]:
    """Ограничивает яндексовые роутеры режимом 'ym', чтобы в 'ytm' не ловили чужие апдейты."""
    for r in routers:
        if id(r) in _guarded_routers:
            continue
        r.message.filter(_YM)
        r.callback_query.filter(_YM)
        r.inline_query.filter(_YM)
        r.chosen_inline_result.filter(_YM)
        _guarded_routers.add(id(r))
    return routers


def build_router() -> Router:
    root = Router(name="root")
    # Порядок важен: /mode и режим YouTube Music (с фильтром ModeFilter("ytm")) -> общие команды ->
    # админка -> Яндекс (только при mode=='ym': вход, загрузка, скачивание, инлайн, поиск) -> остальное.
    ym_routers = _ym_only(
        stats.router, merge.router, shared.router, upload.router, download.router, inline.router, browse.router,
    )
    root.include_routers(
        shared.join_router, ytm.router, common.router, admin.router, account.router, *ym_routers,
        common.fallback_router,
    )
    return root
