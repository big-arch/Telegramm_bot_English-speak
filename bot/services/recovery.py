"""Durable incoming messages. Effects and saved result share one commit.

Only a deliberate owner retry can replay an ambiguous transport outcome.
There is no automatic foreground send recovery: Telegram has no idempotency key.
"""
import asyncio
import json
import logging
from dataclasses import asdict

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from sqlalchemy import select, update

from bot.config import settings
from bot.db.models import IncomingTurn, Turn
from bot.db.repositories import SessionRepo, TopicRepo, UsageRepo
from bot.db.upsert import insert
from bot.services import conversation, llm
from bot.services.companion_time import utc
from bot.services.fluency import FluencyMetrics
from bot.services.user_locks import user_lock

logger = logging.getLogger(__name__)


class QuotaReached(Exception):
    pass


async def authorized(db, user, record_id):
    row = await db.get(IncomingTurn, record_id)
    if row is None or row.user_id != user.id:
        raise PermissionError('Incoming message is not owned by this learner')
    return row


def _owner(user, row):
    if row.user_id != user.id:
        raise PermissionError('Incoming message is not owned by this learner')


async def receive(db, user, *, chat_id, message_id, modality, transcript=None, metadata=None):
    """Persist original input before downloading/generating; duplicate IDs keep it."""
    async with user_lock(user.id):
        existing = await db.scalar(select(IncomingTurn).where(IncomingTurn.chat_id == chat_id,
                                                              IncomingTurn.message_id == message_id))
        if existing is not None:
            _owner(user, existing)
            return existing
        # Bind context before any download, quota check or other recoverable
        # stage. A later /talk or /today selection cannot relabel this input.
        convo = await SessionRepo(db).active_for(user.id)
        if convo is None:
            topic = await TopicRepo(db).by_slug("free_talk")
            convo = await SessionRepo(db).start(user_id=user.id, persona_key=user.persona_key,
                                               topic_id=topic.id if topic else None)
            if topic:
                convo.opening_line = topic.opening_line
        from bot.services import daily
        data = dict(metadata or {})
        data['daily_selection'] = await daily.capture_selection(db, user, convo)
        stmt = insert(IncomingTurn).values(user_id=user.id, chat_id=chat_id,
            message_id=message_id, modality=modality, transcript=transcript,
            input_json=json.dumps(data), session_id=convo.id, state='received', updated_at=utc())
        await db.execute(stmt.on_conflict_do_nothing(index_elements=['chat_id', 'message_id']))
        await db.commit()
        row = await db.scalar(select(IncomingTurn).where(IncomingTurn.chat_id == chat_id,
                                                        IncomingTurn.message_id == message_id))
        _owner(user, row)
        return row


async def save_transcript(db, user, row, text, *, metrics=None):
    _owner(user, row)
    if row.transcript is None:
        row.transcript = text
        data = json.loads(row.input_json)
        if metrics is not None:
            data['metrics'] = asdict(metrics)
        row.input_json = json.dumps(data)
        row.state = 'received'
        row.updated_at = utc()
        await db.commit()


def save_result(row, result):
    """Flush-only integration hook, called before the main Turn commit."""
    row.turn_id = result.turn.id
    row.session_id = result.turn.session_id
    row.result_json = json.dumps(dict(reply=result.reply,
        assessment=result.assessment.model_dump() if result.assessment else None,
        photo_query=result.photo_query, goals_met=result.goals_met,
        scenario_complete=result.scenario_complete))
    row.state = 'ready'
    row.updated_at = utc()


async def restored(db, row):
    data = json.loads(row.result_json)
    turn = await db.get(Turn, row.turn_id)
    if turn is None:
        raise ValueError('Saved source turn no longer exists')
    return conversation.TurnResult(reply=data['reply'], turn=turn,
        assessment=llm.Assessment.model_validate(data['assessment']) if data['assessment'] else None,
        photo_query=data['photo_query'], goals_met=tuple(data['goals_met']),
        scenario_complete=data['scenario_complete'])


async def check_quota(db, user, row):
    # A saved result has already paid. Replay must also work at the quota boundary.
    if row.result_json or row.modality != 'voice' or not settings.free_daily_turns:
        return
    if await UsageRepo(db).voice_turns_today(user.id, utc().strftime('%Y-%m-%d')) >= settings.free_daily_turns:
        raise QuotaReached()


async def generate(db, user, row, *, convo, topic):
    _owner(user, row)
    async with user_lock(user.id):
        await db.refresh(row)
        if row.result_json:
            return await restored(db, row)
        await db.refresh(user)
        await db.refresh(convo)
        if convo.user_id != user.id or row.session_id != convo.id:
            raise PermissionError('Conversation does not match incoming message')
        if row.transcript is None:
            raise ValueError('Transcript must be saved before generation')
        await check_quota(db, user, row)
        row.state = 'processing'
        row.updated_at = utc()
        await db.commit()
        data = json.loads(row.input_json)
        try:
            return await conversation.process_turn(db, user=user, convo=convo, topic=topic,
                text=row.transcript if row.modality != 'photo' else '', modality=row.modality,
                metrics=FluencyMetrics(**data['metrics']) if data.get('metrics') else None,
                photo_description=row.transcript if row.modality == 'photo' else None,
                image_file_id=data.get('file_id') if row.modality == 'photo' else None,
                incoming=row)
        except BaseException:
            await db.rollback()
            await db.refresh(row)
            await db.refresh(user)
            await db.refresh(convo)
            # The main commit could have completed before an interrupted await.
            if not row.result_json:
                row.state = 'failed'
                row.updated_at = utc()
                await db.commit()
            raise


async def deliver(db, user, row, send, *, explicit=False):
    _owner(user, row)
    async with user_lock(user.id):
        await db.refresh(row)
        if not row.result_json or row.state == 'delivered':
            return False
        eligible = ('ready', 'delivery_failed', 'unknown', 'sending') if explicit else ('ready',)
        # A committed claim prevents two stale sessions delivering one saved result.
        claimed = await db.execute(update(IncomingTurn).where(IncomingTurn.id == row.id,
            IncomingTurn.state.in_(eligible)).values(state='sending', updated_at=utc())
            .execution_options(synchronize_session=False))
        await db.commit()
        if claimed.rowcount != 1:
            await db.refresh(row)
            return False
        try:
            await asyncio.wait_for(send(), timeout=5 * settings.delivery_timeout_seconds + settings.tts_timeout_seconds + settings.companion_timeout_seconds)
        except BaseException as exc:
            await db.rollback()
            await db.refresh(row)
            await db.refresh(user)
            row.state = ('delivery_failed' if isinstance(exc, (
                TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter)) else 'unknown')
            row.updated_at = utc()
            await db.commit()
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            logger.warning('incoming delivery failed id=%s error=%s', row.id, type(exc).__name__)
            return False
        row.state = 'delivered'
        row.updated_at = utc()
        await db.commit()
        return True
