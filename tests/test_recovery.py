"""Durable input identity, bounded providers and owner-authorized replay."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from bot.config import settings
from bot.db.base import Base, engine, sessionmaker
from bot.db.models import ErrorRecord, Session, Turn, UsageDay, User
from bot.services import conversation, llm, memory, recovery, speak, tts
from bot.services.backends import Usage


@pytest_asyncio.fixture
async def db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessionmaker() as db:
        yield db
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def setup(db, monkeypatch):
    user = User(tg_id=777, first_name='Test')
    db.add(user)
    await db.flush()
    convo = Session(user_id=user.id, persona_key='emma')
    db.add(convo)
    await db.commit()
    reply = AsyncMock(return_value=('What happened next?', Usage(10, 2)))
    assess = AsyncMock(return_value=(llm.Assessment(findings=[], rewritten='', estimated_level='A2',
        lexical_range=20, grammatical_range=20, accuracy=80, new_words=[]), Usage(5, 1)))
    monkeypatch.setattr(llm, 'tutor_reply', reply)
    monkeypatch.setattr(llm, 'assess', assess)
    return user, convo, reply, assess


async def incoming(db, user, message_id=1, modality='text', text='I went shopping yesterday.'):
    return await recovery.receive(db, user, chat_id=777, message_id=message_id,
                                  modality=modality, transcript=text)


async def generate(db, user, convo, row):
    return await recovery.generate(db, user, row, convo=convo, topic=None)


@pytest.mark.asyncio
async def test_duplicate_and_saved_result_retry_do_not_repeat_effects(db, setup, monkeypatch):
    user, convo, reply, assess = setup
    row = await incoming(db, user)
    first = await generate(db, user, convo, row)
    row2 = await incoming(db, user)
    assert row2.id == row.id
    monkeypatch.setattr(settings, 'free_daily_turns', 1)
    again = await generate(db, user, convo, row2)
    assert first.turn.id == again.turn.id
    assert reply.await_count == assess.await_count == 1
    assert await db.scalar(select(func.count(Turn.id))) == 1
    usage = await db.scalar(select(UsageDay))
    assert usage.text_turns == 1
    sent = AsyncMock(side_effect=OSError('transport interrupted'))
    assert not await recovery.deliver(db, user, row, sent)
    assert row.state == 'unknown'
    assert not await recovery.deliver(db, user, row, sent)
    sent.side_effect = None
    assert await recovery.deliver(db, user, row, sent, explicit=True)
    assert sent.await_count == 2
    assert row.state == 'delivered'
    assert not await recovery.deliver(db, user, row, sent, explicit=True)
    assert reply.await_count == assess.await_count == 1


@pytest.mark.asyncio
async def test_owner_mismatch_cannot_generate_or_replay(db, setup):
    user, convo, reply, assess = setup
    row = await incoming(db, user)
    stranger = User(tg_id=778)
    db.add(stranger)
    await db.commit()
    with pytest.raises(PermissionError):
        await recovery.authorized(db, stranger, row.id)
    with pytest.raises(PermissionError):
        await recovery.generate(db, stranger, row, convo=convo, topic=None)
    sent = AsyncMock()
    with pytest.raises(PermissionError):
        await recovery.deliver(db, stranger, row, sent, explicit=True)
    sent.assert_not_awaited()
    reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_timeout_keeps_transcript_for_retry_after_fresh_session(db, setup, monkeypatch):
    user, convo, reply, assess = setup
    async def blocked(**kwargs):
        await asyncio.Event().wait()
    monkeypatch.setattr(llm, 'tutor_reply', blocked)
    monkeypatch.setattr(settings, 'turn_timeout_seconds', .02)
    row = await incoming(db, user, modality='voice')
    ids = user.id, convo.id, row.id
    with pytest.raises(TimeoutError):
        await generate(db, user, convo, row)
    assert await db.scalar(select(func.count(Turn.id))) == 0
    assert row.state == 'failed'
    monkeypatch.setattr(llm, 'tutor_reply', reply)
    async with sessionmaker() as fresh:
        user2 = await fresh.get(User, ids[0])
        convo2 = await fresh.get(Session, ids[1])
        saved = await recovery.authorized(fresh, user2, ids[2])
        assert saved.transcript == 'I went shopping yesterday.'
        await generate(fresh, user2, convo2, saved)
        assert saved.turn_id
    assert reply.call_args.kwargs['history'][-1]['content'] == 'I went shopping yesterday.'


@pytest.mark.asyncio
async def test_two_messages_same_user_serialize_and_include_prior_turn(db, setup, monkeypatch):
    user, convo, reply, assess = setup
    one = await incoming(db, user, 1)
    two = await incoming(db, user, 2, text='Then I went home.')
    ids = user.id, convo.id, one.id, two.id
    entered = asyncio.Event()
    release = asyncio.Event()
    seen = []
    async def slow_reply(**kwargs):
        seen.append(kwargs['history'])
        if len(seen) == 1:
            entered.set()
            await release.wait()
        return 'Tell me more.', Usage()
    monkeypatch.setattr(llm, 'tutor_reply', slow_reply)
    async def run(row_id):
        async with sessionmaker() as fresh:
            u = await fresh.get(User, ids[0])
            c = await fresh.get(Session, ids[1])
            row = await recovery.authorized(fresh, u, row_id)
            await generate(fresh, u, c, row)
    a = asyncio.create_task(run(ids[2]))
    await entered.wait()
    b = asyncio.create_task(run(ids[3]))
    await asyncio.sleep(0)
    assert len(seen) == 1
    release.set()
    await asyncio.gather(a, b)
    assert [m['content'] for m in seen[1]][-3:] == ['I went shopping yesterday.', 'Tell me more.', 'Then I went home.']
    await db.refresh(convo)
    assert convo.turn_count == 2


@pytest.mark.asyncio
async def test_optional_memory_never_blocks_primary_reply(db, setup, monkeypatch):
    user, convo, reply, assess = setup
    entered = asyncio.Event()
    async def blocked(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(memory, 'refresh', blocked)
    row = await incoming(db, user)
    result = await asyncio.wait_for(generate(db, user, convo, row), .5)
    assert result.reply
    assert not entered.is_set()  # due batches are owned by existing worker


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['none', 'error', 'timeout'])
async def test_tts_failure_and_dead_provider_deliver_text(db, monkeypatch, outcome):
    async def synth(*args, **kwargs):
        if outcome == 'error':
            raise OSError('provider down')
        if outcome == 'timeout':
            await asyncio.Event().wait()
        return None
    monkeypatch.setattr(tts, 'synthesize', synth)
    monkeypatch.setattr(settings, 'tts_timeout_seconds', .01)
    class Action:
        async def __aenter__(self): pass
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(speak.ChatActionSender, 'record_voice', lambda **kwargs: Action())
    bot = SimpleNamespace(send_message=AsyncMock(return_value='delivered'), send_voice=AsyncMock())
    from bot import personas
    assert await speak.send_spoken(bot, db, chat_id=777, text='Hello!', persona=personas.get('emma'), level='A2') == 'delivered'
    bot.send_message.assert_awaited_once()
    bot.send_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_handler_voice_retry_uses_saved_transcript_and_original_message(db, setup, monkeypatch):
    from datetime import datetime
    from aiogram.types import CallbackQuery, Chat, Message, User as TgUser, Voice
    from bot.callbacks import RecoverCB
    from bot.handlers import conversation as handler
    from bot.services import stt
    user, convo, reply, assess = setup
    statuses = []
    class Status:
        async def edit_text(self, text, **kwargs): statuses.append((text, kwargs))
        async def delete(self): pass
    async def answer(self, *args, **kwargs):
        return Status()
    monkeypatch.setattr(Message, 'answer', answer)
    monkeypatch.setattr(stt, 'transcribe', AsyncMock(return_value=SimpleNamespace(
        text='I went shopping yesterday.', is_empty=False, words=[], duration=2)))
    monkeypatch.setattr(handler, '_reply', AsyncMock(side_effect=OSError('failed send')))
    monkeypatch.setattr(handler.roleplay, 'after_turn', AsyncMock())
    bot = SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(file_path='file')),
                          download_file=AsyncMock(return_value=SimpleNamespace(read=lambda: b'audio')))
    message = Message(message_id=42, date=datetime.now(), chat=Chat(id=777, type='private'),
        from_user=TgUser(id=777, is_bot=False, first_name='Test'),
        voice=Voice(file_id='voice', file_unique_id='v', duration=2))
    await handler.on_voice(message, db, user, bot)
    from bot.db.models import IncomingTurn
    row = await db.scalar(select(IncomingTurn))
    assert row.state == 'unknown' and row.transcript == 'I went shopping yesterday.'
    assert statuses[-1][1]['reply_markup'].inline_keyboard[0][0].callback_data == RecoverCB(record_id=row.id).pack()
    async def query_answer(self, *args, **kwargs): pass
    monkeypatch.setattr(CallbackQuery, 'answer', query_answer)
    query = CallbackQuery(id='retry', from_user=message.from_user, chat_instance='c',
        message=message, data=RecoverCB(record_id=row.id).pack())
    handler._reply.side_effect = None
    await handler.retry_turn(query, RecoverCB(record_id=row.id), db, user, bot)
    assert row.state == 'delivered'
    assert reply.await_count == assess.await_count == 1
    assert stt.transcribe.await_count == 1
    assert bot.download_file.await_count == 1
    assert handler.roleplay.after_turn.call_args.kwargs['learner_message_id'] == 42
    await handler.on_voice(message, db, user, bot)
    assert handler._reply.await_count == 2


@pytest.mark.asyncio
async def test_media_failure_retry_downloads_original_and_has_no_learning_effects(db, setup, monkeypatch):
    from datetime import datetime
    from aiogram.types import CallbackQuery, Chat, Message, User as TgUser, Voice
    from bot.callbacks import RecoverCB
    from bot.handlers import conversation as handler
    from bot.services import stt
    user, convo, reply, assess = setup
    statuses = []
    class Status:
        async def edit_text(self, text, **kwargs): statuses.append((text, kwargs))
        async def delete(self): pass
    async def answer(self, *args, **kwargs): return Status()
    async def qanswer(self, *args, **kwargs): pass
    monkeypatch.setattr(Message, 'answer', answer)
    monkeypatch.setattr(CallbackQuery, 'answer', qanswer)
    bot = SimpleNamespace(get_file=AsyncMock(side_effect=OSError('download down')),
                          download_file=AsyncMock(return_value=SimpleNamespace(read=lambda: b'audio')))
    monkeypatch.setattr(stt, 'transcribe', AsyncMock(return_value=SimpleNamespace(
        text='I went shopping yesterday.', is_empty=False, words=[], duration=2)))
    monkeypatch.setattr(handler, '_reply', AsyncMock())
    monkeypatch.setattr(handler.roleplay, 'after_turn', AsyncMock())
    message = Message(message_id=43, date=datetime.now(), chat=Chat(id=777, type='private'),
        from_user=TgUser(id=777, is_bot=False, first_name='Test'),
        voice=Voice(file_id='original-voice', file_unique_id='v', duration=2))
    await handler.on_voice(message, db, user, bot)
    from bot.db.models import IncomingTurn
    row = await db.scalar(select(IncomingTurn))
    assert row.state == 'media_failed' and row.transcript is None
    assert await db.scalar(select(func.count(Turn.id))) == 0
    assert 'распознавание' in statuses[-1][1]['reply_markup'].inline_keyboard[0][0].text
    bot.get_file.side_effect = None
    bot.get_file.return_value = SimpleNamespace(file_path='file')
    query = CallbackQuery(id='retry', from_user=message.from_user, chat_instance='c', message=message)
    await handler.retry_turn(query, RecoverCB(record_id=row.id), db, user, bot)
    assert row.state == 'delivered'
    assert bot.get_file.call_args.args == ('original-voice',)
    assert reply.await_count == 1


@pytest.mark.asyncio
async def test_cached_audio_unknown_outcome_never_synthesizes_or_sends_again(db, monkeypatch):
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendVoice
    from bot.db.repositories import AudioCacheRepo
    from bot import personas
    monkeypatch.setattr(AudioCacheRepo, 'get', AsyncMock(return_value='cached'))
    monkeypatch.setattr(tts, 'synthesize', AsyncMock(return_value=None))
    class Action:
        async def __aenter__(self): pass
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(speak.ChatActionSender, 'record_voice', lambda **kwargs: Action())
    bot = SimpleNamespace(send_voice=AsyncMock(side_effect=TelegramNetworkError(method=SendVoice(chat_id=777, voice='cached'), message='lost response')),
        send_message=AsyncMock())
    with pytest.raises(TelegramNetworkError):
        await speak.send_spoken(bot, db, chat_id=777, text='Hello!', persona=personas.get('emma'), level='A2')
    bot.send_voice.assert_awaited_once()
    tts.synthesize.assert_not_awaited()
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_voice_transport_falls_back_to_plain_text(db, monkeypatch):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendVoice
    from bot import personas
    monkeypatch.setattr(tts, 'synthesize', AsyncMock(return_value=b'audio'))
    class Action:
        async def __aenter__(self): pass
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(speak.ChatActionSender, 'record_voice', lambda **kwargs: Action())
    bot = SimpleNamespace(send_voice=AsyncMock(side_effect=TelegramBadRequest(method=SendVoice(chat_id=777, voice='v'), message='VOICE_INVALID')),
        send_message=AsyncMock(return_value='delivered'))
    assert await speak.send_spoken(bot, db, chat_id=777, text='Rock & roll <3', persona=personas.get('emma'), level='A2') == 'delivered'
    assert bot.send_message.call_args.kwargs['parse_mode'] is None


@pytest.mark.asyncio
async def test_learning_effects_and_daily_attribution_commit_with_saved_result_once(db, setup, monkeypatch):
    from bot.db.models import DailyPractice, LearningEvent, UserCard
    from bot.services import daily
    user, convo, reply, assess = setup
    user.timezone = 'UTC'
    plan = await daily.get_or_create(db, user)
    await daily.select_task(db, user, plan, convo, kind='skill')
    await db.commit()
    assessment = assess.return_value[0]
    assessment.findings = [llm.Finding(original_span='went', correction='go', category='tense_aspect',
        severity='noticeable', explanation='Example')]
    assessment.new_words = ['grocery']
    row = await incoming(db, user, modality='voice')
    await generate(db, user, convo, row)
    await generate(db, user, convo, row)
    assert await db.scalar(select(func.count(Turn.id))) == 1
    assert await db.scalar(select(func.count(ErrorRecord.id))) == 1
    assert await db.scalar(select(func.count(UserCard.id))) == 1
    assert await db.scalar(select(func.count(DailyPractice.turn_id))) == 1
    usage = await db.scalar(select(UsageDay))
    assert usage.voice_turns == 1 and usage.llm_input_tokens == 15
    assert plan.skill_completed_at
    monkeypatch.setattr(settings, 'free_daily_turns', 1)
    await generate(db, user, convo, row)  # saved voice replay bypasses quota
    second = await incoming(db, user, 2, modality='voice')
    with pytest.raises(recovery.QuotaReached):
        await generate(db, user, convo, second)
    assert reply.await_count == assess.await_count == 1


@pytest.mark.asyncio
async def test_failed_atomic_unit_rolls_back_learning_before_retry(db, setup, monkeypatch):
    from bot.db.models import IncomingTurn, UserCard
    from bot.services import daily
    user, convo, reply, assess = setup
    original = daily.update_completion
    monkeypatch.setattr(daily, 'update_completion', AsyncMock(side_effect=RuntimeError('db hook failed')))
    row = await incoming(db, user)
    with pytest.raises(RuntimeError):
        await generate(db, user, convo, row)
    assert row.result_json is None and row.turn_id is None and row.state == 'failed'
    assert await db.scalar(select(func.count(Turn.id))) == 0
    assert await db.scalar(select(func.count(UsageDay.id))) == 0
    assert convo.turn_count == 0
    monkeypatch.setattr(daily, 'update_completion', original)
    await generate(db, user, convo, row)
    assert await db.scalar(select(func.count(Turn.id))) == 1
    assert convo.turn_count == 1


@pytest.mark.asyncio
async def test_optional_assessor_timeout_and_failure_still_save_primary_reply(db, setup, monkeypatch):
    user, convo, reply, assess = setup
    async def blocked(**kwargs): await asyncio.Event().wait()
    monkeypatch.setattr(llm, 'assess', blocked)
    monkeypatch.setattr(settings, 'turn_timeout_seconds', .02)
    row = await incoming(db, user)
    result = await generate(db, user, convo, row)
    assert result.reply and result.assessment is None and row.result_json


@pytest.mark.asyncio
async def test_tutor_failure_cancels_inflight_optional_calls(db, setup, monkeypatch):
    user, convo, reply, assess = setup
    started = asyncio.Event()
    cancelled = asyncio.Event()
    async def blocked(**kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    async def failed(**kwargs):
        await started.wait()
        raise OSError('provider failed')
    monkeypatch.setattr(llm, 'assess', blocked)
    monkeypatch.setattr(llm, 'tutor_reply', failed)
    row = await incoming(db, user)
    with pytest.raises(OSError):
        await generate(db, user, convo, row)
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_real_webhook_waits_for_durable_dispatch_and_keeps_rapid_inputs(db, setup, monkeypatch, aiohttp_client):
    from datetime import datetime, timezone
    from aiogram import Bot, Dispatcher, Router
    from aiogram.types import Message
    import bot.__main__ as entry
    from bot.handlers import conversation as handler
    from bot.middlewares import DbSessionMiddleware, ThrottlingMiddleware, UserMiddleware
    from bot.db.models import IncomingTurn
    user, convo, reply, assess = setup
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []
    async def blocked(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        return 'What happened next?', Usage()
    monkeypatch.setattr(llm, 'tutor_reply', blocked)
    class Status:
        async def edit_text(self, *args, **kwargs): pass
        async def delete(self): pass
    async def answer(self, *args, **kwargs): return Status()
    monkeypatch.setattr(Message, 'answer', answer)
    monkeypatch.setattr(handler, '_reply', AsyncMock())
    monkeypatch.setattr(handler.roleplay, 'after_turn', AsyncMock())
    monkeypatch.setattr(entry, 'attach_companion_worker', lambda *args: None)
    monkeypatch.setattr(settings, 'webhook_base_url', 'https://example.onrender.com')
    dp = Dispatcher()
    dp.update.outer_middleware(DbSessionMiddleware(sessionmaker))
    dp.update.outer_middleware(UserMiddleware())
    dp.message.outer_middleware(ThrottlingMiddleware(period=60))
    router = Router()
    router.message.register(handler.on_text)
    dp.include_router(router)
    bot = Bot(token='123456789:AAFakeTokenForTestsOnly_xxxxxxxxxxxxx')
    app = entry.build_app(bot, dp, secret='test-secret')
    app.on_startup.clear()
    app.on_cleanup.clear()
    client = await aiohttp_client(app)
    def update(number):
        return {'update_id': number, 'message': {'message_id': number,
            'date': int(datetime.now(timezone.utc).timestamp()), 'chat': {'id': 777, 'type': 'private'},
            'from': {'id': 777, 'is_bot': False, 'first_name': 'Test'}, 'text': f'Message {number}'}}
    headers = {'X-Telegram-Bot-Api-Secret-Token': 'test-secret'}
    first = asyncio.create_task(client.post(settings.webhook_path, json=update(51), headers=headers))
    await asyncio.wait_for(entered.wait(), 2)
    async with sessionmaker() as check:
        saved = await check.scalar(select(IncomingTurn))
        assert saved.transcript == 'Message 51' and saved.state == 'processing'
    early_ack = first.done()  # dispatch is still running; do not ACK it yet
    second = asyncio.create_task(client.post(settings.webhook_path, json=update(52), headers=headers))
    release.set()
    responses = await asyncio.gather(first, second)
    assert [response.status for response in responses] == [200, 200]
    duplicate = await client.post(settings.webhook_path, json=update(51), headers=headers)
    assert duplicate.status == 200
    assert not early_ack
    assert len(calls) == 2
    async with sessionmaker() as check:
        assert await check.scalar(select(func.count(IncomingTurn.id))) == 2
        assert await check.scalar(select(func.count(Turn.id))) == 2
    await bot.session.close()


@pytest.mark.asyncio
async def test_preintake_exception_must_not_be_acknowledged_as_durable(db, setup):
    from aiogram.types import ErrorEvent, Update
    import bot.__main__ as entry
    user, convo, reply, assess = setup
    update = Update.model_validate({'update_id': 90, 'message': {'message_id': 90, 'date': 1,
        'chat': {'id': 777, 'type': 'private'}, 'from': {'id': 777, 'is_bot': False, 'first_name': 'Test'},
        'text': 'Please help me practise.'}})
    event = ErrorEvent(update=update, exception=RuntimeError('intake failed'))
    with pytest.raises(RuntimeError, match='intake failed'):
        await entry.require_durable_intake(event)
    row = await incoming(db, user, 90)
    saved = await entry.require_durable_intake(event)
    assert saved.id == row.id


@pytest.mark.asyncio
async def test_optional_picture_timeout_does_not_cost_saved_primary_reply(db, setup, monkeypatch):
    from bot.handlers import conversation as handler
    from bot.services import images
    user, convo, reply, assess = setup
    async def blocked(*args, **kwargs): await asyncio.Event().wait()
    monkeypatch.setattr(images, 'find', blocked)
    monkeypatch.setattr(settings, 'companion_timeout_seconds', .01)
    spoken = AsyncMock()
    monkeypatch.setattr(handler, 'send_spoken', spoken)
    bot = SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock())
    await handler._reply(bot, db, chat_id=777, convo=convo, user=user,
                         text='Here is a photo. What do you see?', photo_query='park', turn_id=1)
    spoken.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('modality, failure, original_scene', [
    ('voice', 'media', True), ('photo', 'media', True),
    ('voice', 'quota', True), ('voice', 'media', False),
])
async def test_retry_keeps_original_session_before_media_or_quota_exit(db, setup, monkeypatch, modality, failure, original_scene):
    from datetime import datetime
    from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, User as TgUser, Voice
    from bot import scenarios
    from bot.callbacks import RecoverCB
    from bot.db.models import DailyPractice, IncomingTurn
    from bot.db.repositories import SessionRepo, UsageRepo
    from bot.handlers import conversation as handler
    from bot.services import daily, roleplay, stt, vision
    from bot.services.companion_time import utc
    user, original, reply, assess = setup
    original_id = original.id
    if original_scene:
        original.scenario_key = 'coffee'
    else:
        # Exercise automatic free-session creation before a failed download.
        original.finished_at = utc()
    await db.commit()
    class Status:
        async def edit_text(self, *args, **kwargs): pass
        async def delete(self): pass
    async def answer(self, *args, **kwargs): return Status()
    async def qanswer(self, *args, **kwargs): pass
    monkeypatch.setattr(Message, 'answer', answer)
    monkeypatch.setattr(CallbackQuery, 'answer', qanswer)
    monkeypatch.setattr(handler, '_reply', AsyncMock())
    monkeypatch.setattr(handler.roleplay, 'after_turn', AsyncMock())
    monkeypatch.setattr(roleplay, 'check_goals', AsyncMock(return_value={0}))
    monkeypatch.setattr(stt, 'transcribe', AsyncMock(return_value=SimpleNamespace(
        text='I would like a coffee please.', is_empty=False, words=[], duration=2)))
    monkeypatch.setattr(vision, 'available', lambda: True)
    monkeypatch.setattr(vision, 'describe', AsyncMock(return_value=('A cup of coffee.', Usage(), [])))
    bot = SimpleNamespace(get_file=AsyncMock(side_effect=OSError('download unavailable')),
        download_file=AsyncMock(return_value=SimpleNamespace(read=lambda: b'media')))
    if failure == 'quota':
        monkeypatch.setattr(settings, 'free_daily_turns', 1)
        await UsageRepo(db).bump(user_id=user.id, day=utc().strftime('%Y-%m-%d'), voice_turns=1)
        await db.commit()
    media = {'voice': Voice(file_id='original', file_unique_id='v', duration=2)} if modality == 'voice' else {
        'photo': [PhotoSize(file_id='original', file_unique_id='p', width=10, height=10)]}
    message = Message(message_id=101, date=datetime.now(), chat=Chat(id=777, type='private'),
        from_user=TgUser(id=777, is_bot=False, first_name='Test'), **media)
    await (handler.on_voice if modality == 'voice' else handler.on_photo)(message, db, user, bot)
    row = await db.scalar(select(IncomingTurn))
    intended = await SessionRepo(db).active_for(user.id)
    intended_id = original_id if original_scene else intended.id if intended is not None else None
    # Save observed early binding but finish the switch/retry before asserting.
    early_session_id = row.session_id
    replacement = await SessionRepo(db).start(user_id=user.id, persona_key='emma', topic_id=None)
    replacement.scenario_key = 'hotel'
    await db.commit()
    # Even duplicate delivery of the old input cannot rebind it to the new scene.
    await (handler.on_voice if modality == 'voice' else handler.on_photo)(message, db, user, bot)
    bot.get_file.side_effect = None
    bot.get_file.return_value = SimpleNamespace(file_path='file')
    monkeypatch.setattr(settings, 'free_daily_turns', 0)
    query = CallbackQuery(id='retry-original', from_user=message.from_user, chat_instance='c', message=message)
    await handler.retry_turn(query, RecoverCB(record_id=row.id), db, user, bot)
    turn = await db.get(Turn, row.turn_id)
    await db.refresh(replacement)
    assert intended_id is not None and early_session_id == intended_id
    assert row.session_id == turn.session_id == intended_id
    assert replacement.turn_count == 0 and not replacement.goals_done
    if original_scene and modality == 'voice':
        assert roleplay.check_goals.call_args.args[0].key == 'coffee'
        await db.refresh(original)
        assert scenarios.parse_done(original.goals_done) == {0}
    else:
        roleplay.check_goals.assert_not_awaited()
    assert await db.scalar(select(func.count(DailyPractice.turn_id))) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('original_kind', [None, 'conversation', 'skill'])
async def test_delayed_input_never_earns_a_later_daily_selection(db, setup, monkeypatch, original_kind):
    from bot.db.models import DailyPractice
    from bot.services import daily
    user, convo, reply, assess = setup
    plan = await daily.get_or_create(db, user)
    if original_kind:
        await daily.select_task(db, user, plan, convo, kind=original_kind)
        await db.commit()
    # The saved input predates a later selection in exactly the same Session.
    row = await incoming(db, user, 102, modality='voice')
    reply.side_effect = RuntimeError('first generation failed')
    with pytest.raises(RuntimeError):
        await generate(db, user, convo, row)
    assert row.state == 'failed' and row.result_json is None
    await db.refresh(plan)  # rollback expired the independently loaded plan
    reply.side_effect = None
    selected_later = 'conversation' if original_kind == 'skill' else 'skill'
    await daily.select_task(db, user, plan, convo, kind=selected_later)
    await db.commit()
    duplicate = await incoming(db, user, 102, modality='voice', text='A changed payload')
    assert duplicate.id == row.id and duplicate.transcript == 'I went shopping yesterday.'
    await generate(db, user, convo, row)
    evidence = await db.scalar(select(DailyPractice))
    if original_kind is None:
        assert evidence is None
        assert reply.call_args.kwargs['topic_goal'] is None
    else:
        assert evidence.kind == original_kind and evidence.plan_id == plan.id
        expected = plan.skill_prompt if original_kind == 'skill' else plan.conversation_prompt
        assert expected in reply.call_args.kwargs['topic_goal']
    assert plan.active_task == selected_later  # retry never changes current UI choice
    assert not getattr(plan, f'{selected_later}_completed_at')
    await generate(db, user, convo, row)
    assert reply.await_count == assess.await_count == 2
