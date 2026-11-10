"""Explicit initiative consent and memory controls, reachable from /settings."""
import html
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from bot.callbacks import CompanionCB
from bot.db.models import User
from bot.services import memory, proactive
from bot.services.companion_time import utc

router = Router(name="companion")


def summary(user):
    mode = f"до {user.proactive_limit} в день" if user.proactive_limit else "выключены"
    tz = user.timezone if user.timezone_confirmed else "нужно выбрать"
    paused = "\n⏸ Пауза до " + utc(user.proactive_paused_until).strftime("%d.%m %H:%M UTC") if user.proactive_paused_until and utc(user.proactive_paused_until) > utc() else ""
    return ("💬 <b>Пиши мне первым</b>\n\n"
            "Я ИИ-собеседник. Могу продолжить нашу тему или предложить короткую практику. "
            "Это максимум, а не обязательное число сообщений.\n\n"
            f"Обращения: <b>{mode}</b>\nЧасовой пояс: <b>{html.escape(tz)}</b>{paused}\n\n"
            "Окна: 10–12, 15–17 и 19–21 по твоему времени. "
            "После двух обращений без ответа подожду твоей обычной реплики.")


def companion_kb(user):
    kb = InlineKeyboardBuilder()
    for text, action in (("Пиши мне первым · до 3 в день", "three"), ("До 1 в день", "one"),
                         ("Выключить", "off"), ("Пауза на сутки", "pause"),
                         ("Мой часовой пояс", "zone"), ("Посмотреть память", "memory")):
        kb.button(text=text, callback_data=CompanionCB(action=action))
    kb.adjust(1)
    return kb.as_markup()


def timezone_kb(limit=0):
    kb = InlineKeyboardBuilder()
    for label, name in (("UTC", "UTC"), ("Москва", "Europe/Moscow"), ("Берлин", "Europe/Berlin"),
                        ("Алматы", "Asia/Almaty"), ("Токио", "Asia/Tokyo"), ("Нью-Йорк", "America/New_York")):
        # Keep callback shape compatible with already-sent keyboards, but a
        # zone selection never carries consent from another point in time.
        kb.button(text=label, callback_data=CompanionCB(action="setzone", value=name))
    kb.adjust(2)
    return kb.as_markup()


async def memory_text(db, user, *, now=None):
    stored = html.escape((await memory.stored_context(db, user, now=now) or "Пока ничего не сохранено.")[:3200])
    return ("🧠 <b>Память собеседника</b>\n\n" + stored + "\n\n"
            "Сохраняю подтверждённые реплики, чтобы продолжать темы. "
            "Очистка удалит заметки и исключит старую историю из будущего построения памяти. "
            "Учебная история и прогресс останутся.")


def memory_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="Очистить память", callback_data=CompanionCB(action="clear"))
    kb.button(text="Настройки обращений", callback_data=CompanionCB(action="back"))
    kb.adjust(1)
    return kb.as_markup()


@router.message(Command("companion"))
async def cmd_companion(message: Message, user: User):
    await message.answer(summary(user), reply_markup=companion_kb(user))


@router.message(Command("memory"))
async def cmd_memory(message: Message, session: AsyncSession, user: User):
    await message.answer(await memory_text(session, user), reply_markup=memory_kb())


@router.message(Command("forget"))
async def cmd_forget(message: Message, session: AsyncSession, user: User):
    await memory.clear(session, user)
    await message.answer("Память очищена. Старые разговоры не станут новыми заметками.", reply_markup=memory_kb())


@router.message(Command("pause"))
async def cmd_pause(message: Message, session: AsyncSession, user: User):
    await proactive.pause(session, user)
    await message.answer("Инициативные сообщения на паузе на сутки.", reply_markup=companion_kb(user))


@router.message(Command("timezone"))
async def cmd_timezone(message: Message, session: AsyncSession, user: User):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 1:
        await message.answer("Выбери местное время или напиши /timezone Europe/Paris либо /timezone UTC+05:30.",
                             reply_markup=timezone_kb(user.proactive_limit))
        return
    try:
        await proactive.configure(session, user, limit=user.proactive_limit, timezone_name=parts[1].strip())
    except ValueError:
        await message.answer("Не узнал пояс. Пример: /timezone Europe/Paris или /timezone UTC+05:30.")
        return
    await message.answer(summary(user), reply_markup=companion_kb(user))


@router.callback_query(CompanionCB.filter())
async def choose(query: CallbackQuery, callback_data: CompanionCB, session: AsyncSession, user: User):
    await query.answer()
    if not isinstance(query.message, Message):
        return
    action = callback_data.action
    if action in ("one", "three"):
        limit = 1 if action == "one" else 3
        if not user.timezone_confirmed:
            await query.message.edit_text(
                "Сначала выбери часовой пояс: Telegram не сообщает местное время. "
                "После выбора нажми «Пиши мне первым» или «До 1 в день» ещё раз. "
                "Другой пояс: /timezone Europe/Paris или /timezone UTC+05:30.", reply_markup=timezone_kb())
            return
        await proactive.configure(session, user, limit=limit)
    elif action == "off":
        await proactive.configure(session, user, limit=0)
    elif action == "pause":
        await proactive.pause(session, user)
    elif action == "zone":
        await query.message.edit_text("Выбери пояс или напиши /timezone Europe/Paris либо /timezone UTC+05:30.",
                                      reply_markup=timezone_kb(user.proactive_limit))
        return
    elif action == "setzone":
        try:
            await proactive.configure(session, user, limit=user.proactive_limit, timezone_name=callback_data.value)
        except ValueError:
            await query.message.answer("Не удалось сохранить настройку. Открой /settings ещё раз.")
            return
    elif action in ("memory", "clear"):
        if action == "clear":
            await memory.clear(session, user)
        await query.message.edit_text(await memory_text(session, user), reply_markup=memory_kb())
        return
    elif action != "back":
        return
    await query.message.edit_text(summary(user), reply_markup=companion_kb(user))
