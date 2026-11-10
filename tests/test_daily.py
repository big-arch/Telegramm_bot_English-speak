from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from bot.db.base import Base, engine, sessionmaker
from bot.db.models import ErrorRecord, Initiative, ReviewLog, Session, Turn, User, UserCard, Word
from bot.db.repositories import SessionRepo

NOW = datetime(2026, 11, 10, 23, 30, tzinfo=timezone.utc)

@pytest_asyncio.fixture
async def db():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    async with sessionmaker() as db:
        yield db
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all)

async def learner(db, **kw):
    u = User(tg_id=99, timezone='UTC+02:00', timezone_confirmed=True, **kw)
    db.add(u)
    await db.commit()
    return u

async def turn(db, u, s, at, **kw):
    t = Turn(user_id=u.id, session_id=s.id, modality='text', user_text='I like to walk in the park today with friends', assistant_text='Fine', accuracy_score=80, created_at=at, **kw)
    db.add(t)
    await db.flush()
    from bot.services.daily import record_turn
    await record_turn(db, u, t)
    return t

@pytest.mark.asyncio
async def test_start_opens_immediate_emma_question_and_repeat_preserves_choices(db):
    from bot.handlers.start import cmd_start
    u = await learner(db)
    message = SimpleNamespace(answer=AsyncMock())
    state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock())
    await cmd_start(message, state, u, db)
    s = await SessionRepo(db).active_for(u.id)
    assert s and s.persona_key == 'emma' and s.opening_line.endswith('?')
    assert u.productive_level == 'A2'
    assert any('Emma' in str(c) and '?' in str(c) for c in message.answer.call_args_list)
    assert not state.set_state.called
    assert any('start:configure' in str(c) for c in message.answer.call_args_list)
    u.persona_key, u.productive_level, u.goal = 'jake', 'B2', 'work'
    await db.commit()
    await cmd_start(message, state, u, db)
    assert (await SessionRepo(db).active_for(u.id)).id == s.id
    assert (u.persona_key, u.productive_level, u.goal) == ('jake', 'B2', 'work')

@pytest.mark.asyncio
async def test_plan_stable_local_date_three_due_cards_and_same_proactive_prompt(db):
    from bot.services import daily, proactive
    u = await learner(db, goal='work')
    for i in range(5):
        w = Word(lemma=f'word{i}', pos='noun')
        db.add(w)
        await db.flush()
        db.add(UserCard(user_id=u.id, word_id=w.id, due_at=NOW-timedelta(days=1)))
    await db.commit()
    p = await daily.get_or_create(db, u, now=NOW)
    assert p.local_day == '2026-11-11'
    assert len(daily.card_ids(p)) == 3
    prompt = p.conversation_prompt
    u.goal = 'travel'
    await db.commit()
    assert (await daily.get_or_create(db, u, now=NOW)).conversation_prompt == prompt
    text, usage = await proactive.practice_invitation(db, u, now=NOW)
    assert prompt in text
    assert 'yesterday' not in text.lower()
    assert (await daily.get_or_create(db, u, now=NOW+timedelta(days=1))).id != p.id

@pytest.mark.asyncio
async def test_plan_marks_only_real_linked_practice_and_selected_card_reviews(db):
    from bot.services import daily
    u = await learner(db)
    w = Word(lemma='walk', pos='verb'); db.add(w); await db.flush()
    card = UserCard(user_id=u.id, word_id=w.id, due_at=NOW)
    db.add(card); await db.commit()
    p = await daily.get_or_create(db, u, now=NOW)
    assert not (await daily.status(db, u, p, now=NOW))['conversation']
    s = await daily.begin(db, u, p, kind='conversation', now=NOW)
    assert not (await daily.status(db, u, p, now=NOW))['conversation']
    for i in range(3):
        await turn(db, u, s, NOW+timedelta(minutes=i+1))
    await db.commit()
    st = await daily.status(db, u, p, now=NOW+timedelta(minutes=4))
    assert st['conversation'] and not st['skill'] and not st['cards']
    skill = await daily.begin(db, u, p, kind='skill', now=NOW+timedelta(minutes=5))
    await turn(db, u, skill, NOW+timedelta(minutes=6))
    db.add(ReviewLog(user_id=u.id, card_id=card.id, grade=1, created_at=NOW+timedelta(minutes=7)))
    await db.commit()
    st = await daily.status(db, u, p, now=NOW+timedelta(minutes=8))
    assert st == {'conversation': True, 'skill': True, 'cards': True, 'reviewed': 1, 'total_cards': 1}
    # Persisted completion survives after day end and subsequent reviews/reset.
    assert p.conversation_completed_at and p.skill_completed_at and p.cards_completed_at
    assert (await daily.status(db, u, p, now=NOW+timedelta(days=1)))['cards']

@pytest.mark.asyncio
async def test_repeating_error_category_not_single_incident_and_no_fake_vocabulary(db):
    from bot.services import daily
    u = await learner(db)
    s = Session(user_id=u.id, persona_key='emma'); db.add(s); await db.flush()
    for i in range(3):
        t = await turn(db, u, s, NOW-timedelta(days=2, minutes=i))
        db.add(ErrorRecord(user_id=u.id, turn_id=t.id, category='article' if i < 2 else 'tense_aspect', severity='minor', original_span='a', correction='the', created_at=t.created_at))
    await db.commit()
    p = await daily.get_or_create(db, u, now=NOW)
    assert p.skill_category == 'article'
    assert daily.card_ids(p) == []
    assert 'вчера' not in daily.render(p, await daily.status(db,u,p,now=NOW)).lower()

@pytest.mark.asyncio
async def test_progress_uses_local_periods_word_denominators_and_voice_only_wpm(db):
    from bot.services.progress import snapshot
    u = await learner(db)
    s = Session(user_id=u.id, persona_key='emma'); db.add(s); await db.flush()
    # Local November 11, current window Nov 5..11, previous Oct 29..Nov 4.
    for day in (datetime(2026,11,5,0,tzinfo=timezone.utc), datetime(2026,10,30,0,tzinfo=timezone.utc)):
        for i in range(5):
            t = await turn(db,u,s,day+timedelta(minutes=i), error_count=2)
            t.words_per_minute = 999  # bogus legacy text WPM must not enter speech metrics
    t = await turn(db,u,s,datetime(2026,11,4,22,1,tzinfo=timezone.utc), error_count=0)
    t.modality, t.audio_seconds, t.word_count, t.words_per_minute = 'voice', 30, 20, 40
    # A photo and unassessed utterance are not grammar evidence.
    t = await turn(db,u,s,NOW, error_count=100); t.modality='photo'
    t = await turn(db,u,s,NOW); t.accuracy_score=None
    await db.commit()
    data = await snapshot(db,u,now=NOW)
    assert data.comparable
    assert data.current.valid_turns == 6 and data.previous.valid_turns == 5
    assert data.current.errors_per_100_words == pytest.approx(100*10/70)
    assert data.previous.errors_per_100_words == pytest.approx(20)
    assert data.current.wpm == 40 and data.previous.wpm is None
    assert data.current.active_days == 2

@pytest.mark.asyncio
async def test_progress_requires_five_valid_turns_in_each_window_and_dst(db):
    from bot.services.progress import snapshot, render
    u = await learner(db); u.timezone='America/New_York'
    s = Session(user_id=u.id, persona_key='emma'); db.add(s); await db.flush()
    now = datetime(2026,11,3,3,tzinfo=timezone.utc) # local Nov 2, after fall-back
    for i in range(5):
        await turn(db,u,s,datetime(2026,10,27,5,tzinfo=timezone.utc)+timedelta(minutes=i))
    for i in range(4):
        await turn(db,u,s,datetime(2026,10,26,3,tzinfo=timezone.utc)+timedelta(minutes=i))
    await db.commit()
    data = await snapshot(db,u,now=now)
    assert data.current.valid_turns == 5 and data.previous.valid_turns == 4
    assert not data.comparable
    assert 'минимум 5' in render(data)

@pytest.mark.asyncio
async def test_events_are_idempotent_and_retention_distinguishes_next_and_later_local_days(db):
    from bot.services import analytics
    from bot.db.models import LearningEvent
    u = await learner(db)
    s = Session(user_id=u.id, persona_key='emma'); db.add(s); await db.flush()
    for at in (NOW, NOW+timedelta(hours=23), NOW+timedelta(days=3)):
        await turn(db,u,s,at)
    await analytics.capture(db,u,'debrief',str(s.id),now=NOW)
    await analytics.capture(db,u,'debrief',str(s.id),now=NOW)
    await db.commit()
    assert await db.scalar(select(func.count()).select_from(LearningEvent)) == 1
    result = await analytics.aggregate(db,now=NOW+timedelta(days=5))
    assert result['next_day_returned'] == 1 and result['later_returned'] == 1
    assert result['next_day_eligible'] == 1 and result['later_eligible'] == 1
    assert result['events']['debrief'] == 1
    assert 'Fine' not in repr(result) and 'friends' not in repr(result)

@pytest.mark.asyncio
async def test_reply_attribution_once_latest_delivered_within_24_hours(db):
    from bot.services import proactive, analytics
    u=await learner(db)
    for i, age, state in ((0,25,'sent'),(1,2,'sent'),(2,1,'unknown')):
        db.add(Initiative(user_id=u.id,local_day='2026-11-11',slot=i,scheduled_at=NOW-timedelta(hours=age),window_end=NOW,status=state,sent_at=NOW-timedelta(hours=age)))
    await db.commit()
    await proactive.note_reply(db,u,now=NOW)
    await proactive.note_reply(db,u,now=NOW+timedelta(minutes=1))
    await db.commit()
    data=await analytics.aggregate(db,now=NOW)
    assert data['events']['initiative_answer'] == 1
    rows=list(await db.scalars(select(Initiative).order_by(Initiative.slot)))
    assert rows[0].replied_at is None and rows[1].replied_at and rows[2].replied_at is None

@pytest.mark.asyncio
async def test_finished_events_once_and_empty_sessions_do_not_count(db):
    from bot.services.analytics import aggregate
    u=await learner(db)
    repo=SessionRepo(db)
    empty=await repo.start(user_id=u.id,persona_key='emma',topic_id=None)
    await repo.finish(empty,summary=None,accuracy=None,wpm=None)
    assert (await aggregate(db))['events']['first_conversation']==0
    for _ in range(2):
        s=await repo.start(user_id=u.id,persona_key='emma',topic_id=None)
        await turn(db,u,s,datetime.now(timezone.utc))
        await repo.finish(s,summary=None,accuracy=None,wpm=None)
    assert (await aggregate(db))['events']['first_conversation']==1

@pytest.mark.asyncio
async def test_review_completion_shared_evidence_deduplicates_plan_and_queue(db):
    from bot.services import analytics,daily
    u=await learner(db)
    w=Word(lemma='walk',pos='verb'); db.add(w); await db.flush()
    c=UserCard(user_id=u.id,word_id=w.id,due_at=NOW); db.add(c); await db.commit()
    p=await daily.get_or_create(db,u,now=NOW)
    await analytics.reviewed(db,u,c,4,now=NOW)
    c.state='archived'; c.last_reviewed_at=NOW
    await db.flush()
    await analytics.review_finished(db,u,now=NOW)
    await analytics.review_finished(db,u,now=NOW)
    await db.commit()
    data=await analytics.aggregate(db,now=NOW)
    assert data['events']['card_review']==1
    assert data['events']['review_completed']==1
    assert p.cards_completed_at

@pytest.mark.asyncio
async def test_old_plan_and_active_roleplay_are_protected(db):
    from bot.services import daily
    u=await learner(db)
    p=await daily.get_or_create(db,u,now=NOW)
    s=Session(user_id=u.id,persona_key='emma',scenario_key='cafe'); db.add(s); await db.commit()
    with pytest.raises(ValueError,match='сценарий'):
        await daily.begin(db,u,p,now=NOW)
    assert (await SessionRepo(db).active_for(u.id)).id==s.id
    with pytest.raises(ValueError,match='закончился'):
        await daily.begin(db,u,p,now=NOW+timedelta(days=1))

@pytest.mark.asyncio
async def test_plan_survives_database_session_restart_and_uses_selected_persona(db):
    from bot.services import daily
    u=await learner(db,persona_key='jake')
    p=await daily.get_or_create(db,u,now=NOW)
    assert 'Emma' not in p.conversation_prompt
    async with sessionmaker() as fresh:
        fresh_user=await fresh.get(User,u.id)
        restored=await daily.get_or_create(fresh,fresh_user,now=NOW)
        assert restored.id==p.id and daily.card_ids(restored)==daily.card_ids(p)

@pytest.mark.asyncio
async def test_unknown_and_future_deliveries_are_not_attributed(db):
    from bot.services import proactive,analytics
    u=await learner(db)
    db.add(Initiative(user_id=u.id,local_day='2026-11-11',slot=0,scheduled_at=NOW,
        window_end=NOW,status='sent',sent_at=NOW+timedelta(minutes=1)))
    await db.commit()
    await proactive.note_reply(db,u,now=NOW)
    await db.commit()
    assert (await analytics.aggregate(db,now=NOW))['events']['initiative_answer']==0

@pytest.mark.asyncio
async def test_no_midnight_carryover_in_daily_completion(db):
    from bot.services import daily
    u=await learner(db)
    p=await daily.get_or_create(db,u,now=NOW)
    s=await daily.begin(db,u,p,now=NOW)
    for i in range(3):
        await turn(db,u,s,NOW+timedelta(hours=24,minutes=i))
    await db.commit()
    assert not (await daily.status(db,u,p,now=NOW+timedelta(days=2)))['conversation']

@pytest.mark.asyncio
async def test_real_initiative_send_keeps_exact_daily_task_and_journals_event(db,monkeypatch):
    from bot.config import settings
    from bot.services import daily,proactive,llm
    from bot.services.backends import Usage
    u=await learner(db)
    now=NOW.replace(hour=8,minute=30) # 10:30 local
    u.last_seen_at=now-timedelta(days=1)
    await db.commit()
    await proactive.configure(db,u,limit=3,timezone_name='UTC+02:00')
    p=await daily.get_or_create(db,u,now=now)
    old=await daily.begin(db,u,p,now=now-timedelta(hours=1))
    old.finished_at=now-timedelta(minutes=50)
    await db.commit()
    monkeypatch.setattr(settings,'proactive_enabled',True)
    backend=SimpleNamespace(complete=AsyncMock(return_value=('Tell me about your job?',Usage(12,7))))
    monkeypatch.setattr(llm,'get_backend',lambda:backend)
    row=Initiative(user_id=u.id,local_day=proactive.local_day(u,now),slot=0,scheduled_at=now,
        window_end=now+timedelta(hours=1),status='pending')
    db.add(row);await db.commit()
    bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=33)))
    await proactive.tick(bot,now=now)
    await db.refresh(row);await db.refresh(p)
    assert row.status=='sent'
    assert p.conversation_prompt in row.text
    assert p.session_id==row.session_id and row.session_id!=old.id
    from bot.services.analytics import aggregate
    assert (await aggregate(db,now=now))['events']['initiative']==1

@pytest.mark.asyncio
async def test_real_learning_turns_complete_daily_without_reopening_today(db,monkeypatch):
    from bot.services import conversation,daily,llm,memory
    from bot.services.backends import Usage
    u=await learner(db)
    now=datetime.now(timezone.utc)
    p=await daily.get_or_create(db,u,now=now)
    s=await daily.begin(db,u,p,now=now)
    monkeypatch.setattr(conversation,'utc',lambda value=None: now)
    monkeypatch.setattr(memory,'refresh',AsyncMock(return_value=False))
    monkeypatch.setattr(llm,'tutor_reply',AsyncMock(return_value=('What else do you enjoy?',Usage())))
    a=llm.Assessment(findings=[],rewritten='I like walking.',estimated_level='A2',lexical_range=20,grammatical_range=20,accuracy=90)
    monkeypatch.setattr(llm,'assess',AsyncMock(return_value=(a,Usage())))
    for i in range(3):
        result=await conversation.process_turn(db,user=u,convo=s,topic=None,text='I like walking with friends.',modality='text')
    assert p.conversation_completed_at
    assert result.turn.created_at==now
    assert result.turn.word_count==5
    assert p.conversation_prompt in llm.tutor_reply.call_args.kwargs['topic_goal']

@pytest.mark.parametrize('category',['word_choice','word_form','plural_countability','modality','conditional','register','pronunciation'])
def test_recurrent_skill_has_a_specific_practice(category):
    from bot.services.daily import SKILLS
    assert category in SKILLS

@pytest.mark.asyncio
async def test_same_turn_repeated_findings_do_not_become_a_recurring_skill(db):
    from bot.services import daily
    u=await learner(db)
    s=Session(user_id=u.id,persona_key='emma');db.add(s);await db.flush()
    t=await turn(db,u,s,NOW-timedelta(hours=1))
    for _ in range(2):
        db.add(ErrorRecord(user_id=u.id,turn_id=t.id,category='article',severity='minor',
            original_span='a',correction='the',created_at=t.created_at))
    await db.commit()
    assert (await daily.get_or_create(db,u,now=NOW)).skill_category is None

@pytest.mark.asyncio
async def test_pronunciation_task_needs_real_voice(db):
    from bot.services import daily
    u=await learner(db)
    p=await daily.get_or_create(db,u,now=NOW)
    p.skill_category='pronunciation'
    s=await daily.begin(db,u,p,kind='skill',now=NOW)
    t=await turn(db,u,s,NOW+timedelta(minutes=1))
    await db.commit()
    assert not (await daily.status(db,u,p,now=NOW+timedelta(minutes=2)))['skill']
    t=await turn(db,u,s,NOW+timedelta(minutes=3));t.modality='voice';await db.commit()
    assert (await daily.status(db,u,p,now=NOW+timedelta(minutes=4)))['skill']

@pytest.mark.asyncio
@pytest.mark.parametrize('has_answer',[False,True])
async def test_optional_onboarding_persona_applies_to_empty_first_chat_without_rewriting_history(db,has_answer):
    from bot.handlers.start import cmd_start,pick_persona
    from bot.callbacks import PersonaCB
    u=await learner(db)
    message=SimpleNamespace(answer=AsyncMock())
    state=SimpleNamespace(clear=AsyncMock(),set_state=AsyncMock())
    await cmd_start(message,state,u,db)
    s=await SessionRepo(db).active_for(u.id)
    if has_answer:
        await turn(db,u,s,datetime.now(timezone.utc));await db.commit()
    query=SimpleNamespace(answer=AsyncMock(),message=None)
    await pick_persona(query,PersonaCB(key='jake'),state,db,u,SimpleNamespace())
    assert u.persona_key=='jake'
    assert s.persona_key==('emma' if has_answer else 'jake')


def test_persona_prompt_is_clearly_ai_and_does_not_command_fabricated_real_life():
    from bot.services.prompts import tutor_system
    text=tutor_system(persona_character='You are Emma, 29, from London.',persona_accent='British',
        level='A2',correction_style='balanced',memory=None,weak_categories=[],topic_goal=None)
    assert 'fictional persona' in text
    assert 'You are a person on a voice call' not in text
    assert 'Never invent' in text

@pytest.mark.asyncio
async def test_historical_finished_conversation_is_not_relabelled_as_a_first(db):
    from bot.services import analytics
    u=await learner(db)
    old=Session(user_id=u.id,persona_key='emma',finished_at=NOW-timedelta(days=2));db.add(old);await db.flush()
    await turn(db,u,old,NOW-timedelta(days=2))
    new=Session(user_id=u.id,persona_key='emma');db.add(new);await db.flush()
    await turn(db,u,new,datetime.now(timezone.utc));await db.commit()
    await SessionRepo(db).finish(new,summary=None,accuracy=None,wpm=None)
    assert (await analytics.aggregate(db))['events']['first_conversation']==0

@pytest.mark.asyncio
async def test_latest_daily_selection_survives_restart_and_does_not_finish_abandoned_skill(db):
    from bot.services import daily
    u=await learner(db)
    p=await daily.get_or_create(db,u,now=NOW)
    s=await daily.begin(db,u,p,kind='skill',now=NOW)
    skill_start=p.skill_started_at
    await daily.begin(db,u,p,kind='conversation',now=NOW+timedelta(seconds=1))
    assert p.conversation_prompt in await daily.context(db,u,s,now=NOW)
    async with sessionmaker() as fresh:
        fresh_user=await fresh.get(User,u.id)
        fresh_session=await fresh.get(Session,s.id)
        assert p.conversation_prompt in await daily.context(fresh,fresh_user,fresh_session,now=NOW)
    for i in range(3):
        await turn(db,u,s,NOW+timedelta(minutes=i+1))
    st=await daily.status(db,u,p,now=NOW+timedelta(minutes=4))
    assert st['conversation'] and not st['skill']
    assert p.skill_started_at==skill_start

@pytest.mark.asyncio
async def test_switching_tasks_preserves_real_progress_without_double_counting_taps(db):
    from bot.services import daily
    u=await learner(db)
    p=await daily.get_or_create(db,u,now=NOW)
    s=await daily.begin(db,u,p,now=NOW)
    original=p.conversation_started_at
    for i in range(2):
        await turn(db,u,s,NOW+timedelta(minutes=i+1))
    await daily.begin(db,u,p,kind='skill',now=NOW+timedelta(minutes=3))
    await turn(db,u,s,NOW+timedelta(minutes=4))
    st=await daily.status(db,u,p,now=NOW+timedelta(minutes=5))
    assert st['skill'] and not st['conversation']
    await daily.begin(db,u,p,kind='conversation',now=NOW+timedelta(minutes=6))
    await daily.begin(db,u,p,kind='conversation',now=NOW+timedelta(minutes=7))
    assert p.conversation_started_at==original
    assert not (await daily.status(db,u,p,now=NOW+timedelta(minutes=8)))['conversation']
    await turn(db,u,s,NOW+timedelta(minutes=9))
    assert (await daily.status(db,u,p,now=NOW+timedelta(minutes=10)))['conversation']

@pytest.mark.asyncio
async def test_real_turn_uses_most_recent_selected_daily_task(db,monkeypatch):
    from bot.services import daily,conversation,llm,memory
    from bot.services.backends import Usage
    u=await learner(db)
    now=datetime.now(timezone.utc)
    p=await daily.get_or_create(db,u,now=now)
    s=await daily.begin(db,u,p,kind='skill',now=now)
    await daily.begin(db,u,p,kind='conversation',now=now)
    monkeypatch.setattr(memory,'refresh',AsyncMock(return_value=False))
    monkeypatch.setattr(llm,'tutor_reply',AsyncMock(return_value=('What else?',Usage())))
    monkeypatch.setattr(llm,'assess',AsyncMock(return_value=(None,Usage())))
    await conversation.process_turn(db,user=u,convo=s,topic=None,text='I enjoy long walks with friends.',modality='text')
    assert p.conversation_prompt in llm.tutor_reply.call_args.kwargs['topic_goal']
    assert p.skill_completed_at is None

@pytest.mark.asyncio
async def test_topic_switch_then_explicit_finish_captures_first_once(db):
    from bot.services.analytics import aggregate
    u=await learner(db)
    repo=SessionRepo(db)
    first=await repo.start(user_id=u.id,persona_key='emma',topic_id=None)
    await turn(db,u,first,NOW)
    second=await repo.start(user_id=u.id,persona_key='emma',topic_id=None)
    assert (await aggregate(db))['events']['first_conversation']==0
    await turn(db,u,second,NOW+timedelta(minutes=1))
    await repo.finish(second,summary=None,accuracy=None,wpm=None)
    assert (await aggregate(db))['events']['first_conversation']==1
    await repo.finish(second,summary=None,accuracy=None,wpm=None)
    third=await repo.start(user_id=u.id,persona_key='emma',topic_id=None)
    await turn(db,u,third,NOW+timedelta(minutes=2))
    await repo.finish(third,summary=None,accuracy=None,wpm=None)
    assert (await aggregate(db))['events']['first_conversation']==1

@pytest.mark.asyncio
async def test_saved_daily_evidence_cannot_be_reassigned_after_switch_and_survives_restart(db):
    from bot.db.models import DailyPractice
    from bot.services import daily
    u=await learner(db)
    p=await daily.get_or_create(db,u,now=NOW)
    s=await daily.begin(db,u,p,now=NOW)
    t=await turn(db,u,s,NOW+timedelta(seconds=1))
    await daily.begin(db,u,p,kind='skill',now=NOW)
    await daily.record_turn(db,u,t)
    await daily.record_turn(db,u,t)
    await db.commit()
    evidence=await db.get(DailyPractice,t.id)
    assert evidence.kind=='conversation'
    assert await db.scalar(select(func.count()).select_from(DailyPractice))==1
    async with sessionmaker() as fresh:
        fresh_user=await fresh.get(User,u.id)
        fresh_plan=await daily.get_or_create(fresh,fresh_user,now=NOW)
        fresh_session=await fresh.get(Session,s.id)
        await daily.begin(fresh,fresh_user,fresh_plan,kind='conversation',now=NOW+timedelta(seconds=2))
        for i in range(2):
            await turn(fresh,fresh_user,fresh_session,NOW+timedelta(minutes=i+1))
        st=await daily.status(fresh,fresh_user,fresh_plan,now=NOW+timedelta(minutes=3))
        assert st['conversation'] and not st['skill']

@pytest.mark.asyncio
async def test_daily_attribution_rollback_keeps_evidence_in_same_turn_transaction(db,monkeypatch):
    from bot.db.models import DailyPractice
    from bot.services import daily,conversation,llm,memory
    from bot.services.backends import Usage
    u=await learner(db)
    p=await daily.get_or_create(db,u)
    s=await daily.begin(db,u,p)
    uid=u.id
    monkeypatch.setattr(memory,'refresh',AsyncMock(return_value=False))
    monkeypatch.setattr(llm,'tutor_reply',AsyncMock(return_value=('What else?',Usage())))
    monkeypatch.setattr(llm,'assess',AsyncMock(return_value=(None,Usage())))
    async def stop_before_commit(*args,**kwargs):
        assert await db.scalar(select(func.count()).select_from(DailyPractice))==1
        raise RuntimeError('simulated failure before turn commit')
    monkeypatch.setattr(daily,'update_completion',stop_before_commit)
    with pytest.raises(RuntimeError,match='before turn commit'):
        await conversation.process_turn(db,user=u,convo=s,topic=None,text='I enjoy long walks with friends.',modality='text')
    await db.rollback()
    async with sessionmaker() as fresh:
        assert await fresh.scalar(select(func.count()).select_from(DailyPractice))==0
        assert await fresh.scalar(select(func.count()).select_from(Turn).where(Turn.user_id==uid))==0

@pytest.mark.asyncio
@pytest.mark.parametrize('proactive_session', [False, True])
async def test_daily_hints_follow_displayed_task_after_switch_and_restart(db, monkeypatch, proactive_session):
    from aiogram.types import Chat, Message
    from bot.callbacks import HintCB
    from bot.handlers import conversation, daily as daily_handler
    from bot.services import daily, hints, llm
    from bot.services.backends import Usage

    u = await learner(db)
    plan = await daily.get_or_create(db, u)
    plan.skill_prompt = 'Describe a room. Use a/an for one new thing and the when you mention it again.'
    if proactive_session:
        convo = await SessionRepo(db).start(user_id=u.id, persona_key='emma', topic_id=None)
        assert convo.opening_line is None
    else:
        convo = await daily.begin(db, u, plan)
    original_opener = convo.opening_line
    await db.commit()
    message = Message(message_id=10, date=datetime.now(timezone.utc), chat=Chat(id=u.tg_id, type='private'))
    answers = AsyncMock()
    monkeypatch.setattr(Message, 'answer', answers)
    hints._cache.clear()

    class Backend:
        async def complete_json(self, *, prompt, schema, **kwargs):
            # Expose the actual line sent to the provider in the learner-visible reply.
            line = prompt.split('Their partner just said: "', 1)[1].split('"\n', 1)[0]
            return schema(hints=[hints.Hint(en=line)]), Usage()
    monkeypatch.setattr(llm, 'get_backend', lambda: Backend())

    buttons = []
    for kind in ('conversation', 'skill', 'conversation'):
        query = SimpleNamespace(data=f'daily:{kind}:{plan.id}', message=message, answer=AsyncMock())
        await daily_handler.choose_task(query, db, u)
        shown = answers.call_args
        buttons.append((shown.args[0], shown.kwargs['reply_markup'].inline_keyboard[0][0].callback_data))
    assert convo.opening_line == original_opener

    # Older buttons retain their own task after another selection and a DB-session restart.
    async with sessionmaker() as fresh:
        restored_user = await fresh.get(User, u.id)
        for prompt, raw_callback in (buttons[0], buttons[1], buttons[2], buttons[1]):
            if raw_callback.startswith('hint:'):
                callback = HintCB.unpack(raw_callback)
            else:
                from bot.callbacks import DailyHintCB
                callback = DailyHintCB.unpack(raw_callback)
            before = answers.await_count
            await conversation.give_hint(SimpleNamespace(message=message, answer=AsyncMock()), callback, fresh, restored_user)
            assert answers.await_count == before + 1, 'every daily prompt must offer usable hints'
            assert prompt in answers.call_args.args[0]

        from bot.callbacks import DailyHintCB
        from bot.db.models import DailyPlan
        next_plan = DailyPlan(user_id=u.id, local_day='2099-01-01', timezone_name='UTC',
                              conversation_prompt='What would you like to cook?', skill_prompt='Describe your kitchen.')
        fresh.add(next_plan)
        await fresh.commit()
        await conversation.give_hint(SimpleNamespace(message=message, answer=AsyncMock()),
                                     DailyHintCB(plan_id=next_plan.id, kind='conversation'), fresh, restored_user)
        assert 'What would you like to cook?' in answers.call_args.args[0]

        # A valid button from a different learner cannot expose their plan prompt.
        stranger = User(tg_id=100, timezone='UTC')
        fresh.add(stranger)
        await fresh.commit()
        before = answers.await_count
        await conversation.give_hint(SimpleNamespace(message=message, answer=AsyncMock()), callback, fresh, stranger)
        assert answers.await_count == before
    hints._cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(('offset', 'iana', 'now', 'practice'), [
    ('UTC+14:00', 'Pacific/Kiritimati', datetime(2026, 11, 10, 1, tzinfo=timezone.utc),
     [datetime(2026, 11, 9, 10, 30, tzinfo=timezone.utc), datetime(2026, 11, 9, 9, 30, tzinfo=timezone.utc)]),
    ('UTC+05:30', 'Asia/Kolkata', datetime(2026, 11, 10, 20, tzinfo=timezone.utc),
     [datetime(2026, 11, 10, 18, 45, tzinfo=timezone.utc), datetime(2026, 11, 10, 18, 15, tzinfo=timezone.utc)]),
    ('UTC-05:00', 'America/Lima', datetime(2026, 11, 10, 7, tzinfo=timezone.utc),
     [datetime(2026, 11, 10, 5, 30, tzinfo=timezone.utc), datetime(2026, 11, 10, 4, 30, tzinfo=timezone.utc)]),
])
async def test_streak_uses_supported_offsets_at_local_midnight(db, monkeypatch, offset, iana, now, practice):
    from bot.db import repositories
    u = await learner(db)
    s = Session(user_id=u.id, persona_key='emma')
    db.add(s)
    await db.flush()
    for at in practice:
        await turn(db, u, s, at)
    await db.commit()

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(repositories, 'datetime', FixedDatetime)
    assert await repositories.streak_days(db, u.id, iana) == 2
    assert await repositories.streak_days(db, u.id, offset) == 2
    # Corrupt legacy values retain the previous UTC fallback.
    assert await repositories.streak_days(db, u.id, 'not/a/zone') == 1
