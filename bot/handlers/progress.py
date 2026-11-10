"""Local-week progress with enough assessed speech to support a comparison."""
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession as DbSession

from bot.db.models import User
from bot.services.progress import render, snapshot

router = Router(name="progress")


@router.message(Command("progress"))
async def cmd_progress(message: Message, session: DbSession, user: User) -> None:
    await message.answer(render(await snapshot(session, user)))


@router.message(Command("mistakes"))
async def cmd_mistakes(message: Message, session: DbSession, user: User) -> None:
    await message.answer(render(await snapshot(session, user), categories=True))
