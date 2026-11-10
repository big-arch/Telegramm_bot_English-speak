"""A bounded budget for background LLM work, independent of learner quota."""
import asyncio
from bot.config import settings

# The supported deployment has one process and one event loop.
_slots = asyncio.Semaphore(2)


async def bounded(call):
    async with _slots:
        return await asyncio.wait_for(call(), timeout=settings.companion_timeout_seconds)
