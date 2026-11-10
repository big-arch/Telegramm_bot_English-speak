"""Router assembly.

Order is load-bearing: the first matching handler wins, and `conversation`
contains a catch-all for any non-command text. Registering it before the others
would silently swallow every other feature — the single most common cause of
"my handler never fires".
"""

from aiogram import Router

from bot.handlers import (
    companion,
    daily,
    conversation,
    menu,
    photo,
    progress,
    review,
    roleplay,
    settings,
    start,
    stats,
)

router = Router(name="root")

router.include_router(start.router)
router.include_router(companion.router)
router.include_router(settings.router)
router.include_router(review.router)
router.include_router(progress.router)
router.include_router(daily.router)
router.include_router(photo.router)
router.include_router(stats.router)
router.include_router(roleplay.router)
router.include_router(menu.router)  # its buttons are text; before the catch-all
router.include_router(conversation.router)  # catch-all — must stay last

__all__ = ["router"]
