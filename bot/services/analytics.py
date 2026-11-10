"""Text-free action events and local-date retention, including historical learners."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from types import SimpleNamespace

from sqlalchemy import select

from bot.db.models import LearningEvent, ReviewLog, Turn, User, UserCard
from bot.db.upsert import insert
from bot.services.companion_time import local_day, utc

KINDS = {'first_conversation', 'debrief', 'card_review', 'review_completed',
         'initiative', 'initiative_answer'}


async def capture(db, user, kind, source_key, *, now=None):
    """Flush-only upsert: callers commit with the source action, never store text."""
    if kind not in KINDS or len(str(source_key)) > 96:
        raise ValueError('Unknown event or invalid source key')
    await db.execute(insert(LearningEvent).values(user_id=user.id, kind=kind,
        source_key=str(source_key), local_day=local_day(user, now), created_at=utc(now)
    ).on_conflict_do_nothing(index_elements=[LearningEvent.user_id, LearningEvent.kind, LearningEvent.source_key]))


async def reviewed(db, user, card, grade, *, now=None):
    """Shared chat/Mini App review evidence, captured before changing the card."""
    now = utc(now)
    elapsed = (now-utc(card.last_reviewed_at)).total_seconds()/86400 if card.last_reviewed_at else 0
    log = ReviewLog(user_id=user.id, card_id=card.id, grade=grade,
        elapsed_days=max(0, round(elapsed, 3)), interval_before=card.interval_days,
        ease_before=card.ease, created_at=now)
    db.add(log)
    await db.flush()
    await capture(db, user, 'card_review', f'{local_day(user,now)}:{card.id}', now=now)
    return log


async def review_finished(db, user, *, now=None):
    """A due queue is complete only after its last real answer, once per local day."""
    now = utc(now)
    pending = await db.scalar(select(UserCard.id).where(UserCard.user_id == user.id,
        UserCard.state != 'archived', UserCard.due_at <= now).limit(1))
    if pending is None:
        await capture(db,user,'review_completed',local_day(user,now),now=now)
    from bot.services.daily import update_completion
    await update_completion(db,user,now=now)


async def aggregate(db, *, now=None):
    """Cohorts begin on first substantive practice; immature cohorts are excluded."""
    now = utc(now)
    users = {uid:SimpleNamespace(timezone=tz) for uid,tz in await db.execute(select(User.id,User.timezone))}
    activity = defaultdict(set)
    rows = await db.execute(select(Turn.user_id, Turn.created_at).where(
        Turn.modality.in_(('text','voice')), Turn.user_text != '', Turn.created_at <= now))
    for uid, timestamp in rows:
        if uid in users:
            activity[uid].add(date.fromisoformat(local_day(users[uid], timestamp)))
    result = {'spoke':len(activity), 'returned':0, 'next_day_eligible':0,
        'next_day_returned':0, 'later_eligible':0, 'later_returned':0}
    for uid, days in activity.items():
        first = min(days)
        today = date.fromisoformat(local_day(users[uid],now))
        result['returned'] += len(days)>1
        if first < today:
            result['next_day_eligible'] += 1
            result['next_day_returned'] += first+timedelta(days=1) in days
        if first+timedelta(days=1) < today:
            result['later_eligible'] += 1
            result['later_returned'] += any(d>first+timedelta(days=1) for d in days)
    events = Counter(await db.scalars(select(LearningEvent.kind).where(LearningEvent.created_at<=now)))
    result['events'] = {kind:events[kind] for kind in sorted(KINDS)}
    return result
