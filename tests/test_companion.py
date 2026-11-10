"""Companion contracts against the real SQLite schema; no live transport."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from sqlalchemy import func, select

from bot.config import settings
from bot.db.base import Base, engine, sessionmaker
from bot.db.models import Session, Turn, UsageDay, User
from bot.services import llm
from bot.services.backends import Usage

UTC = timezone.utc
NOW = datetime(2026, 11, 10, 10, 30, tzinfo=UTC)


@pytest_asyncio.fixture
async def db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with sessionmaker() as db:
        yield db
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def learner(db):
    user = User(tg_id=987654321, last_seen_at=NOW - timedelta(days=1))
    db.add(user)
    await db.commit()
    return user


@pytest.fixture
def backend(monkeypatch):
    class Fake:
        def __init__(self):
            self.calls = []
            self.facts = []

        async def complete_json(self, **kwargs):
            self.calls.append(kwargs)
            return kwargs["schema"](facts=self.facts), Usage(21, 8)

        async def complete(self, **kwargs):
            self.calls.append(kwargs)
            return "Want to practise English for two minutes? What made you smile today?", Usage(12, 7)
    fake = Fake()
    monkeypatch.setattr(llm, "get_backend", lambda: fake)
    return fake


async def opt_in(db, user, limit=3):
    from bot.services import proactive
    await proactive.configure(db, user, limit=limit, timezone_name="UTC")


async def due_slot(db, user, *, now=NOW, slot=0):
    from bot.db.models import Initiative
    existing = await db.scalar(select(Initiative).where(
        Initiative.user_id == user.id, Initiative.local_day == now.date().isoformat(), Initiative.slot == slot))
    if existing:
        existing.scheduled_at = now
        await db.commit()
        return existing
    row = Initiative(user_id=user.id, local_day=now.date().isoformat(), slot=slot,
                     scheduled_at=now, window_end=now.replace(hour=12 if slot == 0 else 17 if slot == 1 else 21),
                     status="pending")
    db.add(row)
    await db.commit()
    return row


async def turns(db, user, n=5, *, text="I love cycling.", when=NOW - timedelta(hours=1)):
    convo = await db.scalar(select(Session).where(Session.user_id == user.id))
    if convo is None:
        convo = Session(user_id=user.id, persona_key="emma")
        db.add(convo)
        await db.flush()
    rows = [Turn(user_id=user.id, session_id=convo.id, modality="text", user_text=text,
                 assistant_text="You will move to Paris tomorrow.", created_at=when) for _ in range(n)]
    db.add_all(rows)
    await db.commit()
    return rows


@pytest.mark.asyncio
async def test_requires_individual_opt_in_and_explicit_timezone(db, learner, backend, monkeypatch):
    from bot.services import proactive
    monkeypatch.setattr(settings, "proactive_enabled", True)
    assert learner.proactive_limit == 0 and not learner.timezone_confirmed
    with pytest.raises(ValueError):
        await proactive.configure(db, learner, limit=3)
    with pytest.raises(ValueError):
        await proactive.configure(db, learner, limit=2, timezone_name="UTC")
    with pytest.raises(ValueError):
        await proactive.configure(db, learner, limit=3, timezone_name="Mars/Base")
    await opt_in(db, learner)
    assert learner.timezone_confirmed and learner.proactive_limit == 3
    await proactive.configure(db, learner, limit=0)
    bot = SimpleNamespace(send_message=AsyncMock())
    await proactive.tick(bot, now=NOW)
    bot.send_message.assert_not_called()
    assert not backend.calls


@pytest.mark.asyncio
async def test_slots_are_persisted_local_windows_and_dst(db, learner):
    from bot.services import proactive
    from bot.services.companion_time import zone
    await proactive.configure(db, learner, limit=3, timezone_name="America/New_York")
    for day in (datetime(2026, 3, 8, 5, tzinfo=UTC), datetime(2026, 11, 1, 4, tzinfo=UTC)):
        rows = await proactive.plan_slots(db, learner, now=day)
        again = await proactive.plan_slots(db, learner, now=day)
        assert [r.scheduled_at for r in rows] == [r.scheduled_at for r in again]
        assert len(rows) == 3
        for row, (start, end) in zip(rows, ((10, 12), (15, 17), (19, 21))):
            local = proactive.utc(row.scheduled_at).astimezone(zone(learner.timezone))
            assert start <= local.hour < end
            assert local.date() == day.astimezone(zone(learner.timezone)).date()
    assert zone("UTC+05:30").utcoffset(None) == timedelta(hours=5, minutes=30)


@pytest.mark.asyncio
async def test_sent_initiative_is_history_without_a_fake_learning_turn(db, learner, backend, monkeypatch):
    from bot.services import proactive, conversation
    from bot.db.models import Initiative
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    row = await due_slot(db, learner)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=43)))
    await proactive.tick(bot, now=NOW)
    await db.refresh(row)
    assert row.status == "sent" and row.telegram_message_id == 43
    convo = await db.get(Session, row.session_id)
    assert convo is not None and convo.opening_line is None
    assert await db.scalar(select(func.count()).select_from(Turn)) == 0
    assert convo.turn_count == 0
    delivered = await proactive.history(db, convo.id)
    history = conversation._build_history(convo, [], "Hello", initiatives=delivered)
    assert [m["role"] for m in history] == ["assistant", "user"]
    assert history[0]["content"] == row.text
    assert "Let's start." not in str(history)
    usage = await db.scalar(select(UsageDay).where(UsageDay.user_id == learner.id))
    assert usage.llm_input_tokens == 12 and usage.text_turns == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["quiet", "spacing", "roleplay", "paused", "unanswered", "inactive", "late"])
async def test_ineligible_candidates_do_not_call_provider(db, learner, backend, monkeypatch, condition):
    from bot.services import proactive
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    row = await due_slot(db, learner)
    if condition == "quiet": learner.last_seen_at = NOW - timedelta(minutes=89)
    if condition == "spacing":
        from bot.db.models import Initiative
        db.add(Initiative(user_id=learner.id, local_day="2026-11-09", slot=2, status="unknown",
                          scheduled_at=NOW - timedelta(hours=2), window_end=NOW, sent_at=NOW - timedelta(hours=2)))
    if condition == "roleplay": db.add(Session(user_id=learner.id, persona_key="emma", scenario_key="cafe"))
    if condition == "paused": learner.proactive_paused_until = NOW + timedelta(days=1)
    if condition == "unanswered": learner.proactive_unanswered = 2
    if condition == "inactive": learner.is_active = False
    if condition == "late": row.scheduled_at = NOW - timedelta(minutes=3)
    await db.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    await proactive.tick(bot, now=NOW)
    bot.send_message.assert_not_called()
    assert not backend.calls


@pytest.mark.asyncio
async def test_two_unanswered_pause_until_substantive_reply_not_menu(db, learner, backend, monkeypatch):
    from bot.services import proactive
    from bot.db.models import MemoryFact
    from bot.services.memory import reason_key
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    sources = await turns(db, learner, n=3)
    # Distinct reasons: repeating the generic invitation is separately banned.
    for source, quote in zip(sources, ("I enjoy jazz.", "I love cycling.", "I play chess.")):
        source.user_text = quote
        db.add(MemoryFact(user_id=learner.id, source_turn_id=source.id, quote=quote, kind="interest",
                          reason_key=reason_key(quote), mentioned_at=NOW - timedelta(days=1),
                          expires_at=NOW + timedelta(days=7)))
    learner.memory_cursor = sources[-1].id
    await db.commit()
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=42)))
    for hour, slot in ((10, 0), (15, 1), (19, 2)):
        at = NOW.replace(hour=hour)
        await due_slot(db, learner, now=at, slot=slot)
        await proactive.tick(bot, now=at)
    assert bot.send_message.await_count == 2
    await db.refresh(learner)
    assert learner.proactive_unanswered == 2
    learner.last_seen_at = NOW.replace(hour=19)
    await db.commit()
    assert learner.proactive_unanswered == 2
    await proactive.note_reply(db, learner, now=NOW.replace(hour=20))
    assert learner.proactive_unanswered == 0


@pytest.mark.asyncio
async def test_unknown_and_restart_never_resend_or_enter_history(db, learner, backend, monkeypatch):
    from bot.services import proactive
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    row = await due_slot(db, learner)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError()))
    await proactive.tick(bot, now=NOW)
    await db.refresh(row)
    assert row.status == "unknown"
    assert await proactive.history(db, row.session_id) == []
    await proactive.recover(db)
    await proactive.tick(bot, now=NOW + timedelta(seconds=30))
    assert bot.send_message.await_count == 1
    row.status = "sending"  # process died after request started
    await db.commit()
    await proactive.recover(db)
    await db.refresh(row)
    assert row.status == "unknown"


@pytest.mark.asyncio
async def test_sending_is_committed_before_telegram_and_cancel_is_unknown(db, learner, backend, monkeypatch):
    from bot.services import proactive
    from bot.db.models import Initiative
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    row = await due_slot(db, learner)
    async def send(**kwargs):
        async with sessionmaker() as other:
            saved = await other.get(Initiative, row.id)
            assert saved.status == "sending" and saved.text
            assert await proactive.history(other, saved.session_id) == []
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await proactive.tick(SimpleNamespace(send_message=send), now=NOW)
    await db.refresh(row)
    assert row.status == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [30, 7200])
async def test_429_retry_respects_window_and_does_not_regenerate(db, learner, backend, monkeypatch, after):
    from bot.services import proactive
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    row = await due_slot(db, learner)
    error = TelegramRetryAfter(method=SendMessage(chat_id=learner.tg_id, text="x"), message="wait", retry_after=after)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[error, SimpleNamespace(message_id=44)]))
    await proactive.tick(bot, now=NOW)
    await proactive.tick(bot, now=NOW + timedelta(seconds=10))
    assert bot.send_message.await_count == 1
    await proactive.tick(bot, now=NOW + timedelta(seconds=after))
    await db.refresh(row)
    assert row.status == ("sent" if after == 30 else "failed")
    assert bot.send_message.await_count == (2 if after == 30 else 1)
    assert len(backend.calls) == 1


@pytest.mark.asyncio
async def test_403_disables_only_that_learner(db, learner, backend, monkeypatch):
    from bot.services import proactive
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    row = await due_slot(db, learner)
    error = TelegramForbiddenError(method=SendMessage(chat_id=learner.tg_id, text="x"), message="blocked")
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=error))
    await proactive.tick(bot, now=NOW)
    await db.refresh(row)
    await db.refresh(learner)
    assert row.status == "failed" and not learner.is_active and learner.proactive_limit == 0


@pytest.mark.asyncio
async def test_grounded_memory_after_five_turns_counts_usage_and_excludes_assistant(db, learner, backend):
    from bot.services import memory
    from bot.db.models import MemoryFact
    rows = await turns(db, learner)
    backend.facts = [
        dict(source_turn_id=rows[0].id, quote="I love cycling.", kind="interest", sensitive=False),
        dict(source_turn_id=rows[0].id, quote="You will move to Paris tomorrow.", kind="event", sensitive=False),
        dict(source_turn_id=999, quote="I love cycling.", kind="interest", sensitive=False),
    ]
    assert await memory.refresh(db, learner, now=NOW)
    facts = list(await db.scalars(select(MemoryFact)))
    assert len(facts) == 1 and facts[0].source_turn_id == rows[0].id
    assert learner.memory_summary == 'Learner said: "I love cycling."'
    assert not await memory.refresh(db, learner, now=NOW)
    usage = await db.scalar(select(UsageDay))
    assert usage.llm_input_tokens == 21 and usage.llm_output_tokens == 8
    assert "You will move to Paris" not in backend.calls[0]["prompt"]


@pytest.mark.asyncio
async def test_memory_clear_active_session_watermark_prevents_repopulation(db, learner, backend):
    from bot.services import memory
    from bot.db.models import MemoryFact
    old = await turns(db, learner)
    backend.facts = [dict(source_turn_id=old[0].id, quote="I love cycling.", kind="interest", sensitive=False)]
    await memory.refresh(db, learner, now=NOW)
    await memory.clear(db, learner)
    assert learner.memory_summary is None and learner.memory_watermark == old[-1].id
    await turns(db, learner, n=1, text="I enjoy jazz.")
    # Even a model trying to resurrect an old turn is rejected.
    await memory.refresh(db, learner, force=True, now=NOW)
    assert await db.scalar(select(func.count()).select_from(MemoryFact)) == 0
    assert learner.memory_summary is None


@pytest.mark.asyncio
async def test_idle_memory_runs_with_proactive_disabled_and_rejects_sensitive(db, learner, backend, monkeypatch):
    from bot.services import proactive
    from bot.db.models import MemoryFact
    monkeypatch.setattr(settings, "proactive_enabled", False)
    rows = await turns(db, learner, n=1, text="I lost my job and I feel sad.")
    backend.facts = [dict(source_turn_id=rows[0].id, quote=rows[0].user_text, kind="event", sensitive=False)]
    await proactive.tick(SimpleNamespace(send_message=AsyncMock()), now=NOW)
    assert len(backend.calls) == 1
    assert await db.scalar(select(func.count()).select_from(MemoryFact)) == 0


@pytest.mark.asyncio
async def test_memory_failure_is_bounded_and_not_retried_every_tick(db, learner, backend, monkeypatch):
    from bot.services import memory
    await turns(db, learner)
    backend.complete_json = AsyncMock(side_effect=TimeoutError())
    assert not await memory.refresh(db, learner, now=NOW)
    assert not await memory.refresh(db, learner, now=NOW + timedelta(seconds=30))
    assert backend.complete_json.await_count == 1


@pytest.mark.asyncio
async def test_same_lock_serializes_reply_and_worker_rechecks_after_wait(db, learner, backend, monkeypatch):
    from bot.services import proactive
    from bot.services.user_locks import user_lock
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    await due_slot(db, learner)
    bot = SimpleNamespace(send_message=AsyncMock())
    async with user_lock(learner.id):
        task = asyncio.create_task(proactive.tick(bot, now=NOW))
        await asyncio.sleep(0.01)
        assert not task.done()
        learner.last_seen_at = NOW
        await db.commit()
    await task
    bot.send_message.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["polling", "webhook", "polling_health"])
async def test_worker_cancelled_and_awaited_in_all_hosting_modes(monkeypatch, mode):
    import bot.__main__ as entry
    from bot.services import proactive
    started = asyncio.Event()
    stopped = asyncio.Event()
    async def run(bot):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    monkeypatch.setattr(proactive, "run", run)
    monkeypatch.setattr(entry, "engine", SimpleNamespace(dispose=AsyncMock()))
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()), set_my_commands=AsyncMock(),
                          delete_webhook=AsyncMock(), set_webhook=AsyncMock())
    dp = SimpleNamespace(resolve_used_update_types=lambda: [], start_polling=AsyncMock())
    if mode == "polling":
        async def polling(*args):
            await started.wait()
        monkeypatch.setattr(entry, "run_polling", polling)
        await entry._polling_main(bot, dp)
    else:
        # Exercise the common application lifecycle installed by both hosts.
        from aiohttp import web
        app = web.Application()
        entry.attach_companion_worker(app, bot)
        await app.cleanup_ctx._on_startup(app)
        await started.wait()
        await app.cleanup_ctx._on_cleanup(app)
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_settings_offer_consent_zone_pause_and_memory(db, learner):
    from bot.handlers import companion
    from bot.keyboards.common import settings_kb
    from bot.callbacks import CompanionCB
    callbacks = [b.callback_data for row in settings_kb().inline_keyboard for b in row]
    assert "set:companion" in callbacks and "set:memory" in callbacks
    kb = companion.companion_kb(learner)
    actions = {CompanionCB.unpack(b.callback_data).action for row in kb.inline_keyboard for b in row}
    assert {"one", "three", "off", "pause", "zone", "memory"} <= actions
    message = SimpleNamespace(text="/timezone Asia/Kolkata", answer=AsyncMock())
    await companion.cmd_timezone(message, db, learner)
    assert learner.timezone == "Asia/Kolkata" and learner.timezone_confirmed
    assert learner.proactive_limit == 0  # selecting a zone is not consent
    await companion.cmd_pause(SimpleNamespace(answer=AsyncMock()), db, learner)
    assert learner.proactive_paused_until is not None


@pytest.mark.asyncio
async def test_pending_does_not_catch_up_next_day_or_cross_local_limit(db, learner, backend, monkeypatch):
    from bot.services import proactive
    from bot.db.models import Initiative
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner, limit=1)
    row = await due_slot(db, learner)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=42)))
    await proactive.tick(bot, now=NOW)
    next_at = NOW.replace(hour=15)
    await due_slot(db, learner, now=next_at, slot=1)
    await proactive.tick(bot, now=next_at)
    assert bot.send_message.await_count == 1
    await proactive.tick(bot, now=NOW + timedelta(days=1))
    assert bot.send_message.await_count == 1
    yesterday_pending = await db.scalar(select(Initiative).where(
        Initiative.local_day == NOW.date().isoformat(), Initiative.status == "pending"))
    assert yesterday_pending is None


@pytest.mark.asyncio
async def test_memory_invalid_output_still_accounts_known_provider_usage(db, learner, backend):
    from bot.services import memory
    await turns(db, learner)
    backend.complete_json = AsyncMock(return_value=(None, Usage(100, 12)))
    assert not await memory.refresh(db, learner, now=NOW)
    usage = await db.scalar(select(UsageDay))
    assert usage is not None and usage.llm_input_tokens == 100


@pytest.mark.asyncio
async def test_actual_webhook_shutdown_stops_worker_before_bot_transport(monkeypatch):
    import bot.__main__ as entry
    from bot.services import proactive
    from aiogram import Bot, Dispatcher
    started, stopped = asyncio.Event(), asyncio.Event()
    async def worker(bot):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    monkeypatch.setattr(proactive, "run", worker)
    monkeypatch.setattr(settings, "webhook_base_url", "https://example.test")
    bot = Bot(token="123456:AAFakeTokenForTestsOnly_xxxxxxxxxxxxx")
    monkeypatch.setattr(bot, "set_webhook", AsyncMock())
    monkeypatch.setattr(bot, "set_my_commands", AsyncMock())
    monkeypatch.setattr(entry, "_install_home_button", AsyncMock())
    monkeypatch.setattr(entry, "engine", SimpleNamespace(dispose=AsyncMock()))
    async def close():
        assert stopped.is_set(), "worker must stop before its transport is closed"
    monkeypatch.setattr(bot.session, "close", close)
    app = entry.build_app(bot, Dispatcher(), "secret")
    app.freeze()
    await app.startup()
    await started.wait()
    try:
        await app.shutdown()
    finally:
        await app.cleanup()


@pytest.mark.asyncio
async def test_worker_refreshes_five_turn_memory_without_finish_and_recent_evidence_reaches_reply(db, learner, monkeypatch):
    from bot.services import conversation, memory
    captured = []
    class Backend:
        async def complete(self, **kwargs):
            captured.append(kwargs)
            return "What do you like about it?", Usage(10, 5)
        async def complete_json(self, **kwargs):
            if kwargs["schema"] is memory.Extraction:
                rows = list(await db.scalars(select(Turn).order_by(Turn.id)))
                return memory.Extraction(facts=[memory.Fact(source_turn_id=rows[0].id, quote="I love cycling.",
                                                           kind="interest", sensitive=False)]), Usage(10, 5)
            return None, Usage()
    monkeypatch.setattr(llm, "get_backend", lambda: Backend())
    convo = Session(user_id=learner.id, persona_key="emma")
    db.add(convo)
    await db.commit()
    for _ in range(5):
        await conversation.process_turn(db, user=learner, convo=convo, topic=None,
                                        text="I love cycling.", modality="text")
    assert learner.memory_summary is None
    from bot.services import proactive
    await proactive.tick(SimpleNamespace(send_message=AsyncMock()))
    await db.refresh(learner)
    assert learner.memory_summary and "cycling" in learner.memory_summary
    assert "Learner recently said" in captured[1]["system"]
    assert learner.proactive_unanswered == 0 and learner.last_substantive_at


@pytest.mark.asyncio
async def test_reason_expiry_and_weekly_dedup_include_unknown(db, learner, backend, monkeypatch):
    from bot.services import proactive
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    await due_slot(db, learner)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError()))
    await proactive.tick(bot, now=NOW)
    await due_slot(db, learner, now=NOW.replace(hour=15), slot=1)
    await proactive.tick(bot, now=NOW.replace(hour=15))
    assert bot.send_message.await_count == 1
    assert len(backend.calls) == 1
    # Eight days later the same generic reason is eligible again.
    later = NOW + timedelta(days=8)
    await due_slot(db, learner, now=later)
    await proactive.tick(bot, now=later)
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_expired_memory_and_photo_evidence_cannot_become_reasons(db, learner, backend):
    from bot.services import memory, proactive
    from bot.db.models import MemoryFact
    rows = await turns(db, learner, n=5, when=NOW - timedelta(days=40))
    backend.facts = [dict(source_turn_id=rows[0].id, quote=rows[0].user_text, kind="interest", sensitive=False)]
    await memory.refresh(db, learner, now=NOW)
    assert await db.scalar(select(func.count()).select_from(MemoryFact)) == 0
    rows = await turns(db, learner, n=1)
    rows[0].modality = "photo"
    await db.commit()
    calls = len(backend.calls)
    assert not await memory.refresh(db, learner, force=True, now=NOW)
    assert len(backend.calls) == calls


@pytest.mark.asyncio
async def test_leading_delivered_context_is_sent_to_provider_without_fake_user(backend):
    await llm.tutor_reply(history=[{"role": "assistant", "content": "Our delivered opener"},
                                   {"role": "user", "content": "Yes"}],
                          persona_character="AI friend", persona_accent="British", level="A2",
                          correction_style="balanced")
    assert backend.calls[0]["messages"] == [{"role": "user", "content": "Yes"}]
    assert "Our delivered opener" in backend.calls[0]["system"]


@pytest.mark.asyncio
async def test_polling_transport_is_owned_by_runtime_until_worker_stops(monkeypatch):
    import bot.__main__ as entry
    from bot.services import proactive
    started, stopped = asyncio.Event(), asyncio.Event()
    async def worker(bot):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    async def start_polling(bot, **kwargs):
        await started.wait()
        assert kwargs.get("close_bot_session") is False
    async def close():
        assert stopped.is_set()
    bot = SimpleNamespace(delete_webhook=AsyncMock(), set_my_commands=AsyncMock(),
                          session=SimpleNamespace(close=close))
    dp = SimpleNamespace(start_polling=start_polling, resolve_used_update_types=lambda: [])
    monkeypatch.setattr(proactive, "run", worker)
    monkeypatch.setattr(entry, "engine", SimpleNamespace(dispose=AsyncMock()))
    await entry._polling_main(bot, dp)


@pytest.mark.asyncio
async def test_live_clock_is_rechecked_after_slow_generation(db, learner, backend, monkeypatch):
    from bot.services import proactive
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    row = await due_slot(db, learner, now=NOW.replace(hour=11, minute=59, second=59))
    await db.refresh(learner)
    bot = SimpleNamespace(send_message=AsyncMock())
    await proactive._send(db, learner, row, bot, NOW.replace(hour=11, minute=59, second=59),
                          clock=lambda: NOW.replace(hour=12, minute=0, second=2))
    bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_prepared_retry_cannot_attach_to_a_replaced_conversation(db, learner, backend, monkeypatch):
    from bot.services import proactive
    monkeypatch.setattr(settings, "proactive_enabled", True)
    await opt_in(db, learner)
    old = Session(user_id=learner.id, persona_key="emma")
    db.add(old)
    await db.commit()
    row = await due_slot(db, learner)
    assert await proactive._prepare(db, learner, row, NOW)
    old.finished_at = NOW
    db.add(Session(user_id=learner.id, persona_key="jake"))
    await db.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    await proactive._send(db, learner, row, bot, NOW)
    bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_clearing_memory_removes_preclear_recent_context(db, learner, backend):
    from bot.services import memory
    await turns(db, learner)
    assert "cycling" in await memory.context(db, learner, now=NOW)
    await memory.clear(db, learner)
    assert await memory.context(db, learner, now=NOW) is None


@pytest.mark.asyncio
@pytest.mark.filterwarnings("error:Changing state of started or joined application is deprecated:DeprecationWarning")
async def test_actual_polling_health_lifecycle_joins_polling_and_worker(monkeypatch):
    import bot.__main__ as entry
    from bot.services import proactive
    started, stopped, polling_started, polling_stopped = [asyncio.Event() for _ in range(4)]
    apps = []
    async def worker(bot):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    async def poll(bot, **kwargs):
        assert kwargs.get("close_bot_session") is False
        polling_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            polling_stopped.set()
    async def close():
        assert stopped.is_set() and polling_stopped.is_set()
    bot = SimpleNamespace(session=SimpleNamespace(close=close), delete_webhook=AsyncMock(), set_my_commands=AsyncMock())
    dp = SimpleNamespace(start_polling=poll, resolve_used_update_types=lambda: [])
    monkeypatch.setattr(proactive, "run", worker)
    monkeypatch.setattr(entry, "engine", SimpleNamespace(dispose=AsyncMock()))
    monkeypatch.setattr(entry.web, "run_app", lambda app, **kwargs: apps.append(app))
    entry.run_polling_with_health(bot, dp)
    app = apps[0]
    app.freeze()
    await app.startup()
    await started.wait()
    await polling_started.wait()
    await app.shutdown()
    await app.cleanup()


@pytest.mark.asyncio
async def test_refresh_reloads_clear_watermark_from_other_database_session(db, learner, backend):
    from bot.services import memory
    from bot.db.models import MemoryFact
    rows = await turns(db, learner)
    backend.facts = [dict(source_turn_id=rows[0].id, quote="I love cycling.", kind="interest", sensitive=False)]
    async with sessionmaker() as other:
        stale = await other.get(User, learner.id)
        await other.commit()
        await memory.clear(db, learner)
        assert not await memory.refresh(other, stale, force=True, now=NOW)
    assert await db.scalar(select(func.count()).select_from(MemoryFact)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,quote,question', [
    ('event', 'I have a job interview next week.', 'What would you like to practise for the interview?'),
    ('interest', 'Мне нравится кататься на велосипеде.', 'What do you enjoy most about cycling?'),
    ('topic', 'I want to discuss how cities can reduce traffic.', 'Which change would help traffic in your city?'),
])
async def test_personal_opener_is_generated_from_evidence_and_mention_time(db, learner, monkeypatch, kind, quote, question):
    from bot.services import memory, proactive
    from bot.db.models import MemoryFact
    rows = await turns(db, learner, n=1, text=quote)
    fact = MemoryFact(user_id=learner.id, source_turn_id=rows[0].id, quote=quote, kind=kind,
                      reason_key=memory.reason_key(quote), mentioned_at=NOW - timedelta(days=1),
                      expires_at=NOW + timedelta(days=7))
    db.add(fact)
    await db.commit()
    calls = []
    class Backend:
        async def complete_json(self, **kwargs):
            calls.append(kwargs)
            return kwargs['schema'](source_turn_id=rows[0].id, question=question, supported=True,
                                    unsupported_assumptions=[]), Usage(23, 11)
    monkeypatch.setattr(llm, 'get_backend', lambda: Backend())
    row = await due_slot(db, learner)
    assert await proactive._prepare(db, learner, row, NOW)
    assert row.text == question
    assert len(calls) == 1
    prompt = calls[0]['prompt']
    assert quote in prompt and str(rows[0].id) in prompt
    assert (NOW - timedelta(days=1)).isoformat() in prompt and NOW.isoformat() in prompt
    assert 'A2' in calls[0]['system'] and 'Emma' in calls[0]['system']
    usage = await db.scalar(select(UsageDay))
    assert usage.llm_input_tokens == 23 and usage.llm_output_tokens == 11


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['timeout', 'unsupported', 'wrong_source', 'russian'])
async def test_personal_generation_falls_back_without_copying_source_or_inventing_outcome(db, learner, monkeypatch, outcome):
    from bot.services import memory, proactive
    from bot.db.models import MemoryFact
    rows = await turns(db, learner, n=1, text='Завтра у меня собеседование.')
    db.add(MemoryFact(user_id=learner.id, source_turn_id=rows[0].id, quote=rows[0].user_text, kind='event',
                      reason_key=memory.reason_key(rows[0].user_text), mentioned_at=NOW,
                      expires_at=NOW + timedelta(days=7)))
    await db.commit()
    class Backend:
        async def complete_json(self, **kwargs):
            if outcome == 'timeout': raise TimeoutError()
            return kwargs['schema'](source_turn_id=999 if outcome == 'wrong_source' else rows[0].id,
                                    question='Как прошло собеседование?' if outcome == 'russian' else 'How did the successful interview go?',
                                    supported=outcome != 'unsupported',
                                    unsupported_assumptions=['success'] if outcome == 'unsupported' else []), Usage(5, 2)
    monkeypatch.setattr(llm, 'get_backend', lambda: Backend())
    row = await due_slot(db, learner)
    assert await proactive._prepare(db, learner, row, NOW)
    assert 'Завтра' not in row.text and 'successful' not in row.text and 'Как' not in row.text
    assert row.text.endswith('?')


@pytest.mark.asyncio
@pytest.mark.parametrize('finished', [False, True])
async def test_roleplay_never_becomes_personal_memory_or_recent_context(db, learner, backend, finished):
    from bot.services import memory
    from bot.db.models import MemoryFact
    scene = Session(user_id=learner.id, persona_key='emma', scenario_key='passport',
                    finished_at=NOW if finished else None)
    db.add(scene)
    await db.flush()
    row = Turn(user_id=learner.id, session_id=scene.id, modality='text',
               user_text='I am visiting New York for a conference.', assistant_text='Show your passport.',
               created_at=NOW - timedelta(hours=1))
    db.add(row)
    await db.commit()
    backend.facts = [dict(source_turn_id=row.id, quote=row.user_text, kind='event', sensitive=False)]
    assert not await memory.refresh(db, learner, force=True, now=NOW)
    assert not backend.calls
    assert await memory.context(db, learner, now=NOW) is None
    assert await db.scalar(select(func.count()).select_from(MemoryFact)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('current,stale', [(0, 3), (1, 3), (3, 0)])
async def test_old_timezone_callback_preserves_current_consent(db, learner, current, stale):
    from bot.handlers import companion
    from bot.callbacks import CompanionCB
    from aiogram.types import CallbackQuery, Chat, Message, User as TgUser
    await opt_in(db, learner, limit=current)
    sent = Message(message_id=4, date=NOW, chat=Chat(id=learner.tg_id, type='private'))
    query = CallbackQuery(id='q', from_user=TgUser(id=learner.tg_id, is_bot=False, first_name='T'),
                          chat_instance='ci', message=sent)
    # Real callback path, stub only Telegram methods on the Pydantic classes.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CallbackQuery, 'answer', AsyncMock())
        patch.setattr(Message, 'edit_text', AsyncMock())
        await companion.choose(query, CompanionCB(action='setzone', value='Europe/Berlin', limit=stale), db, learner)
    assert learner.timezone == 'Europe/Berlin'
    assert learner.proactive_limit == current


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['sent', 'unknown'])
async def test_paraphrased_interest_reuses_reason_and_seven_day_cooldown_across_batches(db, learner, backend, status):
    from bot.services import memory, proactive
    from bot.db.models import Initiative, MemoryFact
    rows = await turns(db, learner, text='I love cycling.')
    backend.facts = [dict(source_turn_id=rows[0].id, quote=rows[0].user_text, kind='interest', sensitive=False,
                         topic='cycling')]
    await memory.refresh(db, learner, now=NOW)
    first = await db.scalar(select(MemoryFact))
    key = first.reason_key
    db.add(Initiative(user_id=learner.id, local_day='2026-11-10', slot=0, status=status, reason_key=key,
                      scheduled_at=NOW, window_end=NOW + timedelta(hours=1), sent_at=NOW))
    await db.commit()
    more = await turns(db, learner, text='Cycling is my favourite hobby.', when=NOW + timedelta(hours=3))
    backend.facts = [dict(source_turn_id=more[0].id, quote=more[0].user_text, kind='interest', sensitive=False,
                         topic='biking')]
    await memory.refresh(db, learner, now=NOW + timedelta(hours=4))
    facts = list(await db.scalars(select(MemoryFact)))
    assert len(facts) == 1 and facts[0].reason_key == key
    assert facts[0].quote == more[0].user_text  # refreshed evidence, stable identity
    key_now, reason = await proactive._reason(db, learner, NOW + timedelta(hours=4))
    assert reason is None and key_now == 'practice'
    assert key in backend.calls[-1]['prompt'] and 'I love cycling.' in backend.calls[-1]['prompt']


@pytest.mark.asyncio
async def test_expired_stored_memory_and_view_disappear_without_new_turns(db, learner, backend):
    from bot.services import memory
    from bot.handlers import companion
    rows = await turns(db, learner, text='I have an interview tomorrow.')
    backend.facts = [dict(source_turn_id=rows[0].id, quote=rows[0].user_text, kind='event', sensitive=False)]
    await memory.refresh(db, learner, now=NOW)
    later = NOW + timedelta(days=8)
    assert 'interview' in await memory.context(db, learner, now=NOW)
    assert not await memory.refresh(db, learner, force=True, now=later)
    assert await memory.context(db, learner, now=later) is None
    assert 'interview' not in await companion.memory_text(db, learner, now=later)


@pytest.mark.asyncio
async def test_very_old_unprocessed_recent_evidence_is_not_current_memory(db, learner):
    from bot.services import memory
    await turns(db, learner, n=1, text='My meeting is tomorrow.', when=NOW - timedelta(days=30))
    assert await memory.context(db, learner, now=NOW) is None


@pytest.mark.asyncio
async def test_history_is_bounded_in_sql_and_chronological_provider_budget(db, learner):
    from bot.services import proactive, conversation
    from bot.db.models import Initiative
    convo = Session(user_id=learner.id, persona_key='emma')
    db.add(convo)
    await db.flush()
    for n in range(70):
        at = NOW - timedelta(days=70 - n)
        db.add(Initiative(user_id=learner.id, session_id=convo.id, local_day=at.date().isoformat(), slot=0,
                          scheduled_at=at, sent_at=at, window_end=at + timedelta(hours=1), status='sent',
                          text=f'old invitation {n}'))
    for n in range(12):
        db.add(Turn(user_id=learner.id, session_id=convo.id, modality='text', user_text=f'answer {n}',
                    assistant_text=f'reply {n}', created_at=NOW - timedelta(hours=12 - n)))
    await db.commit()
    sent = await proactive.history(db, convo.id)
    assert len(sent) <= 24 and sent[-1].text == 'old invitation 69'
    past = list(await db.scalars(select(Turn).order_by(Turn.id)))
    messages = conversation._build_history(convo, past, 'my current reply', initiatives=sent)
    assert len(messages) <= 25
    assert messages[-1]['content'] == 'my current reply'
    assert 'old invitation 69' not in str(messages)  # old prompts do not displace recent responses


@pytest.mark.asyncio
@pytest.mark.parametrize('question', ['How did your successful interview go?', 'How was your interview yesterday?',
                                     'Are you ready for your interview on Friday?'])
async def test_event_opener_rejects_unreported_outcome_or_date_assumptions(db, learner, monkeypatch, question):
    from bot.services import companion_opener
    from bot import personas
    fact = SimpleNamespace(source_turn_id=3, quote='I have an interview next week.', kind='event', mentioned_at=NOW)
    class Backend:
        async def complete_json(self, **kwargs):
            return kwargs['schema'](source_turn_id=3, question=question, supported=True,
                                    unsupported_assumptions=[]), Usage(5, 2)
    monkeypatch.setattr(llm, 'get_backend', lambda: Backend())
    result, usage = await companion_opener.generate(learner, personas.get('emma'), fact, now=NOW)
    assert result == companion_opener.fallback('event') and usage.input_tokens == 5


@pytest.mark.asyncio
async def test_semantic_inventory_reuses_id_without_shared_vocabulary(db, learner, backend):
    from bot.services import memory
    from bot.db.models import MemoryFact
    first = await turns(db, learner, text='I spend weekends watching birds.')
    backend.facts = [dict(source_turn_id=first[0].id, quote=first[0].user_text, topic='birdwatching',
                         kind='interest', sensitive=False)]
    await memory.refresh(db, learner, now=NOW)
    old = await db.scalar(select(MemoryFact))
    key = old.reason_key
    second = await turns(db, learner, text='Ornithology fascinates me.', when=NOW + timedelta(hours=1))
    backend.facts = [dict(source_turn_id=second[0].id, quote=second[0].user_text, topic='ornithology',
                         existing_reason_key=key, kind='interest', sensitive=False)]
    await memory.refresh(db, learner, now=NOW + timedelta(hours=2))
    facts = list(await db.scalars(select(MemoryFact)))
    assert len(facts) == 1 and facts[0].reason_key == key and facts[0].quote == second[0].user_text


@pytest.mark.asyncio
async def test_latest_delivered_initiative_survives_shared_history_budget(db, learner):
    from bot.services import conversation
    past = await turns(db, learner, n=12)
    convo = await db.get(Session, past[0].session_id)
    latest = SimpleNamespace(sent_at=NOW, id=99, text='The latest question you are answering')
    messages = conversation._build_history(convo, past, 'Yes', initiatives=[latest])
    assert len(messages) <= 25
    assert messages[-2]['content'] == latest.text


@pytest.mark.asyncio
@pytest.mark.parametrize('question', [
    'How did your successful interview go?',
    'How do you feel after your failed interview?',
    'Congratulations on your interview, what comes next?',
    'How do you feel now that you won the role?',
    'What comes next after you passed the interview?',
    'What would you change after the interview went badly?',
])
async def test_past_event_opener_never_promotes_occurrence_to_outcome(db, learner, monkeypatch, question):
    from bot.services import companion_opener
    from bot import personas
    fact = SimpleNamespace(source_turn_id=3, quote='I attended an interview.', kind='event', mentioned_at=NOW)
    class Backend:
        async def complete_json(self, **kwargs):
            return kwargs['schema'](source_turn_id=3, question=question, supported=True,
                                    unsupported_assumptions=[]), Usage(5, 2)
    monkeypatch.setattr(llm, 'get_backend', lambda: Backend())
    result, usage = await companion_opener.generate(learner, personas.get('emma'), fact, now=NOW)
    assert not companion_opener.safe_event_question(question, fact)
    assert result == companion_opener.fallback('event')
    assert usage.input_tokens == 5 and usage.output_tokens == 2


@pytest.mark.asyncio
async def test_past_event_opener_allows_neutral_followup_without_asserted_outcome(db, learner, monkeypatch):
    from bot.services import companion_opener
    from bot import personas
    fact = SimpleNamespace(source_turn_id=3, quote='I attended an interview.', kind='event', mentioned_at=NOW)
    question = 'How did the interview go?'
    class Backend:
        async def complete_json(self, **kwargs):
            return kwargs['schema'](source_turn_id=3, question=question, supported=True,
                                    unsupported_assumptions=[]), Usage(5, 2)
    monkeypatch.setattr(llm, 'get_backend', lambda: Backend())
    result, usage = await companion_opener.generate(learner, personas.get('emma'), fact, now=NOW)
    assert companion_opener.safe_event_question(question, fact)
    assert result == question and usage.input_tokens == 5


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['sent', 'unknown', 'recovered'])
async def test_stale_two_session_outgoing_claim_sends_once(db, learner, backend, monkeypatch, outcome):
    from bot.db.models import Initiative
    from bot.services import proactive
    monkeypatch.setattr(settings, 'proactive_enabled', True)
    await opt_in(db, learner)
    row = await due_slot(db, learner)
    convo = Session(user_id=learner.id, persona_key=learner.persona_key)
    db.add(convo)
    await db.flush()
    row.session_id = convo.id
    row.text = 'What would you like to practise?'
    row.reason_key = 'practice'
    row.persona_key = learner.persona_key
    await db.commit()
    async with sessionmaker() as stale:
        stale_user = await stale.get(User, learner.id)
        stale_row = await stale.get(Initiative, row.id)
        # Both sessions pass all reads. Consume the slot in the other session
        # immediately before this stale session's conditional send claim.
        monkeypatch.setattr(proactive, '_eligible', AsyncMock(return_value=True))
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
        if outcome == 'unknown':
            bot.send_message.side_effect = OSError('unknown delivery')
        consumed = False
        async def reason(current_db, *args):
            nonlocal consumed
            if current_db is stale and not consumed:
                consumed = True
                if outcome == 'recovered':
                    row.status = 'sending'
                    row.sent_at = NOW
                    await db.commit()
                    await proactive.recover(db)
                else:
                    await proactive._send(db, learner, row, bot, NOW)
            return 'practice', None
        monkeypatch.setattr(proactive, '_reason', reason)
        await proactive._send(stale, stale_user, stale_row, bot, NOW)
        assert bot.send_message.await_count == (0 if outcome == 'recovered' else 1)
        await db.refresh(row)
        assert row.status == ('sent' if outcome == 'sent' else 'unknown')
