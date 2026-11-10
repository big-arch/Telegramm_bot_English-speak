"""Durable, one-process initiative worker. All times in storage are UTC.

The host switch never enables a learner by itself. A committed sending state
is an ambiguity barrier: it is never retried on restart, even if Telegram may
have accepted a request before the process stopped.
"""
import asyncio
import logging
import secrets
from datetime import datetime, time, timedelta

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from sqlalchemy import exists, select, update

from bot import personas
from bot.config import settings
from bot.db.base import sessionmaker
from bot.db.models import Initiative, MemoryFact, Session, Turn, User
from bot.db.repositories import SessionRepo, UsageRepo
from bot.services import companion_opener, llm, memory
from bot.services.companion_provider import bounded
from bot.services.companion_time import local_day, utc, zone
from bot.services.user_locks import user_lock

logger = logging.getLogger(__name__)
WINDOWS = ((10, 12), (15, 17), (19, 21))
CONSUMED = ("sending", "sent", "unknown")


async def configure(db, user, *, limit: int, timezone_name: str | None = None):
    """Persist explicit consent, optionally confirming an IANA zone/offset."""
    if limit not in (0, 1, 3):
        raise ValueError("Choose 0, 1 or 3 initiatives")
    if timezone_name is not None:
        zone(timezone_name)
    if limit and not (timezone_name is not None or user.timezone_confirmed):
        raise ValueError("Explicit timezone is required before opt-in")
    async with user_lock(user.id):
        if timezone_name is not None:
            if user.timezone != timezone_name:
                rows = await db.scalars(select(Initiative).where(Initiative.user_id == user.id, Initiative.status == "pending"))
                for row in rows:
                    row.status = "failed"
            user.timezone = timezone_name
            user.timezone_confirmed = True
        user.proactive_limit = limit
        await db.commit()


async def pause(db, user, *, now=None):
    user.proactive_paused_until = utc(now) + timedelta(days=1)
    await db.commit()


async def note_reply(db, user, *, now=None):
    """Call only after a saved substantive text/voice turn, never a menu tap.

    replied_at is also the one-time attribution hook for later analytics.
    """
    now = utc(now)
    user.proactive_unanswered = 0
    user.last_substantive_at = now
    row = await db.scalar(select(Initiative).where(
        Initiative.user_id == user.id, Initiative.status == "sent",
        Initiative.sent_at >= now - timedelta(hours=24), Initiative.sent_at <= now,
    ).order_by(Initiative.sent_at.desc(), Initiative.id.desc()).limit(1))
    if row and row.replied_at is None and utc(row.sent_at) <= now:
        row.replied_at = now
        from bot.services.analytics import capture
        await capture(db, user, "initiative_answer", str(row.id), now=now)
    await db.flush()


async def plan_slots(db, user, *, now=None):
    """Select each local slot once, with a persisted uniform random moment."""
    now = utc(now)
    tz = zone(user.timezone)
    day = now.astimezone(tz).date()
    rows = list(await db.scalars(select(Initiative).where(
        Initiative.user_id == user.id, Initiative.local_day == day.isoformat(),
    ).order_by(Initiative.slot)))
    present = {r.slot for r in rows}
    for index, (start, end) in enumerate(WINDOWS):
        if index in present:
            continue
        start_at = datetime.combine(day, time(start), tzinfo=tz)
        selected = start_at + timedelta(seconds=secrets.randbelow((end - start) * 3600))
        end_at = datetime.combine(day, time(end), tzinfo=tz)
        row = Initiative(user_id=user.id, local_day=day.isoformat(), slot=index,
                         scheduled_at=utc(selected), window_end=utc(end_at),
                         timezone_name=user.timezone,
                         status="failed" if utc(end_at) <= now else "pending")
        db.add(row)
        rows.append(row)
    await db.commit()
    return sorted(rows, key=lambda row: row.slot)


async def history(db, session_id: int | None, *, limit: int = 24):
    """Recent delivered assistant-only rows, oldest first, bounded in SQL."""
    if session_id is None:
        return []
    rows = list(await db.scalars(select(Initiative).where(
        Initiative.session_id == session_id, Initiative.status == "sent",
    ).order_by(Initiative.sent_at.desc(), Initiative.id.desc()).limit(min(max(limit, 1), 24))))
    return list(reversed(rows))


async def recover(db):
    """Called once before the worker loop, after the previous process stopped."""
    rows = await db.scalars(select(Initiative).where(Initiative.status == "sending"))
    for row in rows:
        row.status = "unknown"
    await db.commit()


async def _eligible(db, user, row, now):
    if (not settings.proactive_enabled or user.proactive_limit not in (1, 3)
            or not user.timezone_confirmed or not user.is_active or user.blocked_at
            or user.proactive_unanswered >= 2
            or (user.proactive_paused_until and utc(user.proactive_paused_until) > now)
            or (user.last_seen_at and now - utc(user.last_seen_at) < timedelta(minutes=90))):
        return False
    if row.local_day != local_day(user, now) or (row.timezone_name and row.timezone_name != user.timezone):
        return False
    tz = zone(user.timezone)
    local = now.astimezone(tz)
    start, end = WINDOWS[row.slot]
    if not (start <= local.hour < end) or now >= utc(row.window_end):
        return False
    convo = await SessionRepo(db).active_for(user.id)
    if convo is not None and convo.scenario_key:
        return False
    consumed = list(await db.scalars(select(Initiative).where(
        Initiative.user_id == user.id, Initiative.status.in_(CONSUMED),
        Initiative.sent_at >= now - timedelta(days=2))))
    today = [r for r in consumed if local_day(user, utc(r.sent_at)) == local_day(user, now)]
    if len(today) >= user.proactive_limit:
        return False
    if any(now - utc(r.sent_at) < timedelta(hours=3) for r in consumed):
        return False
    return True


async def _reason(db, user, now):
    recent = list(await db.scalars(select(Initiative.reason_key).where(
        Initiative.user_id == user.id, Initiative.status.in_(CONSUMED),
        Initiative.sent_at >= now - timedelta(days=7),
    )))
    used = set(recent)
    # Also recognize pre-canonical quote keys already in the journal. A recent
    # older paraphrase must not reopen the same topic after a code upgrade.
    used_quotes = list(await db.scalars(select(MemoryFact.quote).where(
        MemoryFact.user_id == user.id, MemoryFact.reason_key.in_(used))))
    for fact in await memory.facts_for(db, user, now=now):
        if (fact.reason_key not in used and not any(memory.same_topic(fact.quote, quote) for quote in used_quotes)
                and (not fact.used_at or now - utc(fact.used_at) >= timedelta(days=7))):
            return fact.reason_key, fact
    if "practice" not in used:
        return "practice", None
    return None, None


async def practice_invitation(db, user, *, now=None):
    """Use the same stable local-day plan as /today, without a provider call."""
    from bot.services import daily
    from bot.services.backends import Usage
    plan = await daily.get_or_create(db, user, now=now)
    return f'Two minutes of English? {plan.conversation_prompt}', Usage()


async def _prepare(db, user, row, now):
    key, fact = await _reason(db, user, now)
    if key is None:
        row.status = "failed"
        await db.commit()
        return False
    row.reason_key = key
    convo = await SessionRepo(db).active_for(user.id)
    row.persona_key = convo.persona_key if convo else user.persona_key
    row.session_id = convo.id if convo else None
    if fact:
        row.text, usage = await companion_opener.generate(user, personas.get(row.persona_key), fact, now=now)
        await UsageRepo(db).bump(user_id=user.id, day=local_day(user, now),
                                 llm_in=usage.input_tokens, llm_out=usage.output_tokens)
    else:
        practice, plan_usage = await practice_invitation(db, user, now=now)
        await UsageRepo(db).bump(user_id=user.id, day=local_day(user, now),
                                 llm_in=plan_usage.input_tokens, llm_out=plan_usage.output_tokens)
        text, usage = await bounded(lambda: llm.get_backend().complete(
            system=(f"You are {personas.get(row.persona_key).name}, an AI English practice partner. "
                    f"Learner level: {user.productive_level}. Rephrase this specific invitation warmly in "
                    "at most 45 words, keeping its exact task. Never invent a personal fact, event or prior "
                    "conversation. One concrete question, no greeting that implies a real-life meeting."),
            messages=[{"role": "user", "content": practice}], max_tokens=140))
        row.text = text.strip()[:1200] if text and practice.removeprefix("Two minutes of English? ") in text else practice
        await UsageRepo(db).bump(user_id=user.id, day=local_day(user, now),
                                 llm_in=usage.input_tokens, llm_out=usage.output_tokens)
    await db.commit()
    return True


async def _fail_pending(db, row):
    # Never let a stale worker change a reservation another worker consumed.
    await db.execute(update(Initiative).where(Initiative.id == row.id,
        Initiative.status == "pending").values(status="failed")
        .execution_options(synchronize_session=False))
    await db.commit()
    await db.refresh(row)


async def _send(db, user, row, bot, now, *, clock=None):
    await db.refresh(row)
    if row.status != "pending":
        return
    if not row.text:
        try:
            if not await _prepare(db, user, row, now):
                return
        except Exception as exc:
            logger.warning("initiative generation failed user=%s error=%s", user.id, type(exc).__name__)
            await _fail_pending(db, row)
            return
    # Production uses a fresh clock after generation; deterministic tick(now=)
    # freezes time for tests. Never send past a window during a slow provider.
    now = clock() if clock else now
    # Re-load after the provider call, and check under the input lock again.
    await db.refresh(user)
    await db.refresh(row)
    if row.status != "pending":
        return
    if not await _eligible(db, user, row, now):
        await _fail_pending(db, row)
        return
    current_session = await SessionRepo(db).active_for(user.id)
    current_id = current_session.id if current_session else None
    current_persona = current_session.persona_key if current_session else user.persona_key
    if row.session_id != current_id or row.persona_key != current_persona:
        # A prepared retry belongs to the conversation it was generated for.
        # Skip if input during downtime selected a different scene/persona.
        await _fail_pending(db, row)
        return
    key, fact = await _reason(db, user, now)
    # A memory clear/expiry or another consumed reason invalidates prepared text.
    if key != row.reason_key:
        await _fail_pending(db, row)
        return
    # A deployment may briefly overlap workers despite the one-replica config.
    # Stale ORM state must never grant a second send for this same reservation.
    claimed = await db.execute(update(Initiative).where(
        Initiative.id == row.id, Initiative.status == "pending").values(
            status="sending", sent_at=now).execution_options(synchronize_session=False))
    if claimed.rowcount != 1:
        await db.rollback()
        return
    row.status = "sending"
    row.sent_at = now
    user.proactive_unanswered += 1
    await db.commit()  # absolutely before Telegram; restart treats as unknown
    try:
        sent = await asyncio.wait_for(bot.send_message(
            chat_id=user.tg_id, text=row.text, parse_mode=None), timeout=settings.companion_timeout_seconds)
    except TelegramRetryAfter as exc:
        row.status = "pending"
        row.retry_at = now + timedelta(seconds=max(1, exc.retry_after))
        row.sent_at = None
        user.proactive_unanswered = max(0, user.proactive_unanswered - 1)
        if utc(row.retry_at) >= utc(row.window_end):
            row.status = "failed"
        await db.commit()
        return
    except TelegramForbiddenError:
        row.status = "failed"
        row.sent_at = None
        user.proactive_unanswered = max(0, user.proactive_unanswered - 1)
        user.proactive_limit = 0
        user.is_active = False
        user.blocked_at = now
        await db.commit()
        return
    except TelegramBadRequest:
        row.status = "failed"
        row.sent_at = None
        user.proactive_unanswered = max(0, user.proactive_unanswered - 1)
        await db.commit()
        return
    except BaseException as exc:
        # Includes cancellation while awaiting transport: it may have accepted.
        row.status = "unknown"
        if fact:
            fact.used_at = now
        await db.commit()
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            raise
        logger.warning("initiative outcome unknown user=%s error=%s", user.id, type(exc).__name__)
        return
    row.status = "sent"
    row.telegram_message_id = sent.message_id
    row.retry_at = None
    if fact:
        fact.used_at = now
    if row.session_id is None:
        # No phantom open conversation for a failed/ambiguous delivery.
        convo = Session(user_id=user.id, persona_key=row.persona_key, started_at=now)
        db.add(convo)
        await db.flush()
        row.session_id = convo.id
    from bot.services.analytics import capture
    await capture(db, user, "initiative", str(row.id), now=now)
    # A delivered daily invitation participates in the very same plan.
    if row.reason_key == "practice":
        from bot.db.models import DailyPlan
        plan = await db.scalar(select(DailyPlan).where(DailyPlan.user_id == user.id,
            DailyPlan.local_day == local_day(user, now)))
        if plan is not None and not plan.conversation_completed_at:
            from bot.services import daily
            convo = await db.get(Session, row.session_id)
            await daily.select_task(db, user, plan, convo, now=now)
    await db.commit()
    logger.info("initiative sent user=%s slot=%s", user.id, row.slot)


async def tick(bot, *, now=None):
    """One deterministic scheduling/idle-memory pass; fake bot supported."""
    clock = (lambda: utc(now)) if now is not None else utc
    now = clock()
    async with sessionmaker() as db:
        pending_memory = exists(select(Turn.id).join(Session, Session.id == Turn.session_id).where(
            Turn.user_id == User.id, Turn.id > User.memory_cursor,
            Turn.id > User.memory_watermark, Turn.modality.in_(("text", "voice")),
            Session.scenario_key.is_(None)))
        ids = list(await db.scalars(select(User.id).where(
            pending_memory | ((User.proactive_limit > 0) & User.is_active.is_(True)))))
    for user_id in ids:
        async with user_lock(user_id):
            try:
                async with sessionmaker() as db:
                    user = await db.get(User, user_id)
                    await memory.refresh(db, user, now=now)
                    if not settings.proactive_enabled or not user.proactive_limit or not user.timezone_confirmed:
                        continue
                    current = clock()
                    await plan_slots(db, user, now=current)
                    # Also expire yesterday's reservations; never catch them up.
                    rows = list(await db.scalars(select(Initiative).where(
                        Initiative.user_id == user.id, Initiative.status == "pending",
                        Initiative.scheduled_at <= current).order_by(Initiative.scheduled_at)))
                    for row in rows:
                        current = clock()
                        if (row.local_day != local_day(user, current) or current >= utc(row.window_end)
                                or (row.retry_at is None and current - utc(row.scheduled_at) >= timedelta(minutes=2))):
                            await _fail_pending(db, row)
                            continue
                        if row.retry_at and current < utc(row.retry_at):
                            continue
                        if await _eligible(db, user, row, current):
                            await _send(db, user, row, bot, current, clock=clock)
                        else:
                            # Skip rather than postpone a slot until they qualify.
                            await _fail_pending(db, row)
            except Exception as exc:
                logger.warning("companion user failed user=%s error=%s", user_id, type(exc).__name__)


async def run(bot):
    async with sessionmaker() as db:
        await recover(db)
    logger.info("companion worker started proactive_enabled=%s; single process required", settings.proactive_enabled)
    while True:
        try:
            await tick(bot)
        except Exception as exc:
            logger.warning("companion tick failed error=%s", type(exc).__name__)
        await asyncio.sleep(settings.proactive_tick_seconds)
