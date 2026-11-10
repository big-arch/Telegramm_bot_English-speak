"""Daily-plan entry points; buttons launch the existing conversation and review paths."""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.db.models import DailyPlan
from bot.services import daily
from bot.services.user_locks import user_lock

router = Router(name='daily')


def plan_kb(plan):
    kb = InlineKeyboardBuilder()
    kb.button(text='💬 Разговор',callback_data=f'daily:conversation:{plan.id}')
    kb.button(text='🎯 Навык',callback_data=f'daily:skill:{plan.id}')
    if daily.card_ids(plan):
        kb.button(text='🔁 Карточки плана',callback_data=f'daily:cards:{plan.id}')
    kb.adjust(2)
    return kb.as_markup()


@router.message(Command('today'))
async def cmd_today(message, session, user):
    plan = await daily.get_or_create(session,user)
    state = await daily.status(session,user,plan)
    await session.commit()
    await message.answer(daily.render(plan,state),reply_markup=plan_kb(plan))


@router.callback_query(F.data.startswith('daily:'))
async def choose_task(query: CallbackQuery, session, user):
    await query.answer()
    if not isinstance(query.message,Message):
        return
    try:
        _,kind,raw_id = query.data.split(':')
        plan = await session.get(DailyPlan,int(raw_id))
    except (ValueError,AttributeError):
        return
    if plan is None or plan.user_id != user.id:
        return
    async with user_lock(user.id):
        if plan.local_day != daily.local_day(user):
            await query.message.answer('Это прошлый план. Открой /today.')
            return
        if kind == 'cards':
            await _review_cards(query.message,session,user,plan)
            return
        try:
            await daily.begin(session,user,plan,kind=kind)
        except ValueError as exc:
            await query.message.answer(str(exc))
            return
        from bot.keyboards.common import daily_hint_kb
        prompt = plan.conversation_prompt if kind=='conversation' else plan.skill_prompt
        await query.message.answer(prompt,parse_mode=None,reply_markup=daily_hint_kb(plan.id,kind))


async def _review_cards(message,db,user,plan):
    from sqlalchemy import select
    from sqlalchemy.orm import joinedload
    from bot.db.models import ReviewLog,UserCard
    from bot.handlers.review import _prompt
    start,end=daily.bounds(plan)
    reviewed=set(await db.scalars(select(ReviewLog.card_id).where(ReviewLog.user_id==user.id,
        ReviewLog.created_at>=start,ReviewLog.created_at<end)))
    ids=[i for i in daily.card_ids(plan) if i not in reviewed]
    card=await db.scalar(select(UserCard).where(UserCard.user_id==user.id,UserCard.id.in_(ids))
        .order_by(UserCard.due_at,UserCard.id).options(joinedload(UserCard.word)).limit(1))
    if card:
        await _prompt(message,card)
    else:
        await message.answer('Карточки плана повторены или больше не доступны. /today')
