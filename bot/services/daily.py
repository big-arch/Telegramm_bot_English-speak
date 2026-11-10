"""Persist one small plan per local date and derive completion from real actions."""
from __future__ import annotations

import html
import json
from collections import Counter
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select

from bot.db.models import DailyPractice, DailyPlan, ErrorRecord, ReviewLog, Turn, UserCard
from bot.db.repositories import SessionRepo
from bot.db.upsert import insert
from bot.services.companion_time import local_day, utc, zone
from bot.services.feedback import CATEGORY_RU
from bot.services.user_locks import user_lock

INTRO = "What do you like doing in your free time?"
GOAL_PROMPTS = {
    'work': 'What do you do at work, and which part do you enjoy?',
    'travel': 'Where would you like to travel, and what would you do there?',
    'exams': 'Which skill would you like to improve for your exam, and why?',
    'general': 'What do you enjoy doing in your free time, and why?',
}
SKILLS = {
    'article': 'Describe a room. Use a/an for one new thing and the when you mention it again.',
    'tense_aspect': 'Tell me about one thing you did recently and one thing you do regularly.',
    'preposition': 'Describe where things are in your home, using in, on and at.',
    'word_order': 'Describe your usual day in three short sentences, with a subject before each verb.',
    'agreement': 'Describe what you do and what a friend does every day.',
    'word_choice': 'Describe something you enjoy. Then say the same idea with a different word.',
    'word_form': 'Tell me about an activity you enjoy, using a noun, a verb and an adjective about it.',
    'plural_countability': 'Describe what you need to buy. Use some, a little and a few with suitable nouns.',
    'modality': 'Tell me one thing you can do, one thing you should do and one thing you might do.',
    'conditional': 'What would you do if you had a free day tomorrow? Start with If I had...',
    'register': 'Ask a colleague for help politely, then make the same request to a close friend.',
    'pronunciation': 'Send a voice message about a place you like. Say its name slowly, then use it in a sentence.',
}


def card_ids(plan):
    return json.loads(plan.card_ids_json)


def bounds(plan):
    day = date.fromisoformat(plan.local_day)
    tz = zone(plan.timezone_name)
    return utc(datetime.combine(day, time.min, tz)), utc(datetime.combine(day+timedelta(days=1), time.min, tz))


async def get_or_create(db, user, *, now=None):
    now = utc(now)
    async with user_lock(user.id):
        day = local_day(user, now)
        plan = await db.scalar(select(DailyPlan).where(DailyPlan.user_id == user.id, DailyPlan.local_day == day))
        if plan:
            return plan
        rows = await db.execute(select(ErrorRecord.category, func.count(func.distinct(ErrorRecord.turn_id))).where(
            ErrorRecord.user_id == user.id, ErrorRecord.created_at >= now-timedelta(days=14),
            ErrorRecord.created_at <= now).group_by(ErrorRecord.category))
        categories = Counter(dict(rows.all()))
        recurring = [cat for cat, count in categories.most_common() if count >= 2]
        category = recurring[0] if recurring else None
        cards = list(await db.scalars(select(UserCard.id).where(
            UserCard.user_id == user.id, UserCard.due_at <= now, UserCard.state != 'archived'
        ).order_by(UserCard.due_at, UserCard.id).limit(3)))
        has_turn = await db.scalar(select(Turn.id).where(Turn.user_id == user.id,
            Turn.modality.in_(('text','voice'))).limit(1))
        prompt = GOAL_PROMPTS.get(user.goal, GOAL_PROMPTS['general']) if has_turn else INTRO
        skill_prompt = SKILLS.get(category, 'Tell me about something you enjoy. Give one reason using because.')
        await db.execute(insert(DailyPlan).values(user_id=user.id, local_day=day,
            timezone_name=user.timezone, conversation_prompt=prompt, skill_category=category,
            skill_prompt=skill_prompt, card_ids_json=json.dumps(cards), created_at=now
        ).on_conflict_do_nothing(index_elements=[DailyPlan.user_id, DailyPlan.local_day]))
        await db.commit()
        return await db.scalar(select(DailyPlan).where(DailyPlan.user_id == user.id, DailyPlan.local_day == day))


async def begin(db, user, plan, *, kind='conversation', now=None):
    """Reuse free chat, never replace an active scene. A button alone completes nothing."""
    now = utc(now)
    if plan.user_id != user.id or plan.local_day != local_day(user, now):
        raise ValueError('Этот план уже закончился. Открой /today.')
    if kind not in ('conversation', 'skill'):
        raise ValueError('Unknown daily task')
    async with user_lock(user.id):
        convo = await SessionRepo(db).active_for(user.id)
        if convo and convo.scenario_key:
            raise ValueError('Сначала закончи текущий сценарий: /finish. План сохранён.')
        if convo is None:
            convo = await SessionRepo(db).start(user_id=user.id, persona_key=user.persona_key, topic_id=None)
            convo.opening_line = plan.conversation_prompt if kind == 'conversation' else plan.skill_prompt
        await select_task(db, user, plan, convo, kind=kind, now=now)
        await db.commit()
        return convo


async def select_task(db, user, plan, convo, *, kind='conversation', now=None):
    """Flush-only selection; retain first start within the same session and saved evidence."""
    if plan.user_id != user.id or convo.user_id != user.id or kind not in ('conversation', 'skill'):
        raise ValueError('Invalid daily task selection')
    now = utc(now)
    if kind == 'conversation' and plan.session_id != convo.id:
        plan.session_id, plan.conversation_started_at = convo.id, now
    elif kind == 'skill' and plan.skill_session_id != convo.id:
        plan.skill_session_id, plan.skill_started_at = convo.id, now
    plan.active_task = kind
    await db.flush()


async def capture_selection(db, user, convo, *, now=None):
    """Small intake snapshot of the selected task, never a newly created plan."""
    if convo.scenario_key:
        return None
    now = utc(now)
    plan = await db.scalar(select(DailyPlan).where(DailyPlan.user_id == user.id,
        DailyPlan.local_day == local_day(user, now)))
    if plan is None or plan.active_task not in ('conversation', 'skill'):
        return None
    kind = plan.active_task
    session_id = plan.session_id if kind == 'conversation' else plan.skill_session_id
    started = plan.conversation_started_at if kind == 'conversation' else plan.skill_started_at
    if session_id != convo.id or not started or getattr(plan, f'{kind}_completed_at'):
        return None
    prompt = (f'Current daily practice: {plan.skill_prompt}' if kind == 'skill'
              else f'Current daily conversation: {plan.conversation_prompt}')
    return dict(plan_id=plan.id, kind=kind, session_id=convo.id,
                started_at=utc(started).isoformat(), prompt=prompt)


_CURRENT_SELECTION = object()


async def record_turn(db, user, turn, *, selection=_CURRENT_SELECTION):
    """Link a source turn once; recovery may supply its original intake task."""
    if turn.user_id != user.id or turn.modality not in ('text', 'voice') or not turn.user_text.strip():
        return
    now = utc(turn.created_at)
    if selection is _CURRENT_SELECTION:
        plan = await db.scalar(select(DailyPlan).where(DailyPlan.user_id == user.id,
            DailyPlan.local_day == local_day(user, now)))
        if plan is None or plan.active_task not in ('conversation', 'skill'):
            return
        kind = plan.active_task
        session_id = plan.session_id if kind == 'conversation' else plan.skill_session_id
        started = plan.conversation_started_at if kind == 'conversation' else plan.skill_started_at
    else:
        # An explicit no-task snapshot must never fall through to a later choice.
        if not selection or selection.get('kind') not in ('conversation', 'skill'):
            return
        plan = await db.get(DailyPlan, selection['plan_id'])
        if plan is None or plan.user_id != user.id:
            return
        kind, session_id = selection['kind'], selection['session_id']
        started = datetime.fromisoformat(selection['started_at'])
    start, end = bounds(plan)
    if (session_id != turn.session_id or not started or now < max(start, utc(started))
            or now >= end or getattr(plan, f'{kind}_completed_at')):
        return
    await db.execute(insert(DailyPractice).values(turn_id=turn.id, plan_id=plan.id, kind=kind)
        .on_conflict_do_nothing(index_elements=[DailyPractice.turn_id]))


async def context(db, user, convo, *, now=None):
    """Supply only the learner's currently selected daily task, without fallback."""
    plan = await db.scalar(select(DailyPlan).where(DailyPlan.user_id == user.id,
        DailyPlan.local_day == local_day(user, now)))
    if not plan:
        return None
    if (plan.active_task == 'skill' and plan.skill_session_id == convo.id
            and plan.skill_started_at and not plan.skill_completed_at):
        return f'Current daily practice: {plan.skill_prompt}'
    if (plan.active_task == 'conversation' and plan.session_id == convo.id
            and not plan.conversation_completed_at):
        return f'Current daily conversation: {plan.conversation_prompt}'
    return None


async def status(db, user, plan, *, now=None):
    if plan.user_id != user.id:
        raise ValueError('Not your plan')
    now = utc(now)
    start, end = bounds(plan)
    end = min(end, now+timedelta(microseconds=1))
    for kind, session_id, started, required in (
        ('conversation', plan.session_id, plan.conversation_started_at, 3),
        ('skill', plan.skill_session_id, plan.skill_started_at, 1),
    ):
        field = f'{kind}_completed_at'
        if session_id and started and not getattr(plan, field):
            modalities = ('voice',) if kind == 'skill' and plan.skill_category == 'pronunciation' else ('text', 'voice')
            times = list(await db.scalars(select(Turn.created_at).join(DailyPractice, DailyPractice.turn_id == Turn.id).where(
                DailyPractice.plan_id == plan.id, DailyPractice.kind == kind,
                Turn.user_id == user.id,
                Turn.modality.in_(modalities), Turn.user_text != '',
                Turn.created_at >= start, Turn.created_at < end,
            ).order_by(Turn.created_at, Turn.id).limit(required)))
            if len(times) >= required:
                setattr(plan, field, times[-1])
    ids = card_ids(plan)
    reviewed = set(await db.scalars(select(ReviewLog.card_id).where(
        ReviewLog.user_id == user.id, ReviewLog.card_id.in_(ids),
        ReviewLog.created_at >= start, ReviewLog.created_at < end))) if ids else set()
    if ids and len(reviewed) == len(ids) and not plan.cards_completed_at:
        plan.cards_completed_at = now
        from bot.services.analytics import capture
        await capture(db, user, 'review_completed', plan.local_day, now=now)
    await db.flush()
    return {'conversation': bool(plan.conversation_completed_at), 'skill': bool(plan.skill_completed_at),
        'cards': bool(plan.cards_completed_at), 'reviewed': len(ids) if plan.cards_completed_at else len(reviewed),
        'total_cards': len(ids)}


async def update_completion(db, user, *, now=None):
    plan = await db.scalar(select(DailyPlan).where(DailyPlan.user_id == user.id,
        DailyPlan.local_day == local_day(user, now)))
    if plan:
        await status(db, user, plan, now=now)


def render(plan, state):
    check = lambda value: '✅' if value else '○'
    skill = CATEGORY_RU.get(plan.skill_category, 'Короткий ответ с причиной')
    cards = (f"{state['reviewed']}/{state['total_cards']} карточек" if state['total_cards']
             else 'Нет карточек со сроком на момент составления плана')
    return (f'📅 <b>План на {plan.local_day}</b> · {html.escape(plan.timezone_name)}\n\n'
        f"{check(state['conversation'])} Разговор · 3 твоих ответа\n{html.escape(plan.conversation_prompt)}\n\n"
        f"{check(state['skill'])} Навык · {html.escape(skill)} · 1 ответ\n{html.escape(plan.skill_prompt)}\n\n"
        f"{check(state['cards'])} {cards}\n\n<i>Отмечаю сохранённые ответы и повторения. Выполнение — это практика, а не оценка владения навыком.</i>")
