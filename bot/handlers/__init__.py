from aiogram import Router

from bot.handlers import account, admin, browse, common, download, inline, merge, shared, stats, upload, ytm


def build_router() -> Router:
    root = Router(name="root")
    # Порядок важен: /mode и режим YouTube Music (с фильтром ModeFilter("ytm")) -> общие команды ->
    # админка -> Яндекс (вход, загрузка, скачивание, инлайн, поиск) -> остальное.
    root.include_routers(
        shared.join_router, ytm.router, common.router, admin.router, account.router, stats.router, merge.router,
        shared.router, upload.router, download.router, inline.router, browse.router,
        common.fallback_router,
    )
    return root
