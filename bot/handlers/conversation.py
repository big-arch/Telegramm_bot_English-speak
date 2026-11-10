"""The core loop: talk, listen, reply, remember.

Everything here is arranged around one constraint — a learner who waits with no
feedback assumes it broke and sends again, which doubles the load and the bill.
So: acknowledge immediately, do the work, edit the acknowledgement into the
result.
"""

from __future__ import annotations

import asyncio
import html
import json
from contextlib import suppress
import logging
from datetime import datetime, timezone

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession as DbSession

from bot import personas as personas_mod
from bot import scenarios as scenarios_mod
from bot.callbacks import FinishCB, HintCB, TopicCB, RecoverCB
from bot.config import settings
from bot.db.models import ErrorRecord, IncomingTurn, Session, Topic, Turn, User
from bot.db.repositories import ErrorRepo, SessionRepo, TopicRepo, TurnRepo, UsageRepo
from bot.keyboards.common import debrief_kb, opening_kb, reader_kb
from bot.services import conversation as convo_service
from bot.services import feedback, fluency, hints, images, llm, memory, portraits, recovery, stt, vision, wellbeing
from bot.handlers import roleplay
from bot.services.speak import send_spoken
from bot.texts import (
    CRISIS_HELP,
    DAILY_LIMIT_REACHED,
    DEBRIEF_HEADER,
    ERROR_GENERIC,
    LISTENING,
    LOOKING,
    NO_ACTIVE_SESSION,
    PHOTO_NOT_FOUND,
    PHOTO_NOT_READABLE,
    PHOTO_NOT_SUPPORTED,
    PHOTO_TOO_BIG,
    SEND_VOICE_NOT_FILE,
    SESSION_TOO_SHORT,
    THINKING,
    TRANSCRIBE_FAILED,
    VOICE_TOO_LONG,
)

logger = logging.getLogger(__name__)
router = Router(name="conversation")

MIN_TURNS_FOR_DEBRIEF = 2


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


async def _topic_of(session: DbSession, convo: Session) -> Topic | None:
    if convo.topic_id is None:
        return None
    return await session.get(Topic, convo.topic_id)


# --------------------------------------------------------------------------- #
# Starting a conversation
# --------------------------------------------------------------------------- #


@router.message(Command("talk"))
async def cmd_talk(message: Message, session: DbSession, user: User) -> None:
    # Scenes and free topics share one picker; see handlers/roleplay.py.
    await roleplay.show_picker(message, session, user)


@router.callback_query(TopicCB.filter())
async def start_topic(
    query: CallbackQuery,
    callback_data: TopicCB,
    session: DbSession,
    user: User,
    bot: Bot,
) -> None:
    await query.answer()

    topic = await session.get(Topic, callback_data.topic_id)
    if topic is None or not isinstance(query.message, Message):
        return

    convo = await SessionRepo(session).start(
        user_id=user.id, persona_key=user.persona_key, topic_id=topic.id
    )
    convo.opening_line = topic.opening_line
    await session.commit()

    persona = personas_mod.get(user.persona_key)
    header = (
        f"{topic.emoji} <b>{topic.title_ru}</b>\n"
        f"Говоришь с {persona.emoji} {persona.name}\n\n"
        f"<i>Закончить и получить разбор — «🏁 Закончить» внизу</i>"
    )
    # Every conversation opens on who you are talking to. The topic list is
    # replaced rather than left above it, so the chat reads as a scene rather
    # than a menu with a scene underneath.
    if await portraits.send(bot, query.message.chat.id, persona, caption=header):
        await query.message.delete()
    else:
        await query.message.edit_text(header)
    await send_spoken(
        bot,
        session,
        chat_id=query.message.chat.id,
        text=topic.opening_line,
        persona=persona,
        level=user.productive_level,
        caption=topic.opening_line,
        reply_markup=opening_kb(),
    )


@router.callback_query(HintCB.filter())
async def give_hint(
    query: CallbackQuery,
    callback_data: HintCB,
    session: DbSession,
    user: User,
) -> None:
    """Three ways to answer the line this button sits under."""
    if not isinstance(query.message, Message):
        await query.answer()
        return

    if callback_data.turn_id == 0:
        # The opening line of the conversation in progress — not a turn yet.
        convo = await SessionRepo(session).active_for(user.id)
        line = convo.opening_line if convo else None
        cache_key = -convo.id if convo else 0
    else:
        turn = await session.get(Turn, callback_data.turn_id)
        # Callback data is client-supplied; the id in it proves nothing on its
        # own, so a turn that is not theirs is treated as one that is not there.
        line = turn.assistant_text if turn and turn.user_id == user.id else None
        cache_key = callback_data.turn_id

    if not line:
        await query.answer()
        return

    # Acknowledged straight away: generating takes a couple of seconds, and a
    # button that does nothing for two seconds gets pressed again.
    await query.answer("💡 Думаю, как можно ответить…")

    suggestions = await hints.suggest(cache_key, line, user.productive_level)
    if not suggestions:
        await query.message.answer(
            "Не получилось придумать варианты 😕 Попробуй ответить хоть одним словом — "
            "это тоже ответ, и с него легко продолжить."
        )
        return

    await query.message.answer(
        hints.render(suggestions, with_russian=user.productive_level in {"A1", "A2"})
    )


async def _ensure_session(session: DbSession, user: User) -> Session:
    """Get the open conversation, or open a free-talk one.

    Someone who just starts talking should not be told to press a button first.
    """
    repo = SessionRepo(session)
    convo = await repo.active_for(user.id)
    if convo is not None:
        return convo

    topic = await TopicRepo(session).by_slug("free_talk")
    convo = await repo.start(
        user_id=user.id,
        persona_key=user.persona_key,
        topic_id=topic.id if topic else None,
    )
    if topic:
        convo.opening_line = topic.opening_line
        await session.commit()
    return convo


async def _reply(
    bot: Bot,
    session: DbSession,
    *,
    chat_id: int,
    convo: Session,
    user: User,
    text: str,
    photo_query: str | None = None,
    turn_id: int | None = None,
) -> None:
    """Send the tutor's turn: the picture first, then the voice.

    Order matters. The photo arrives while the speech is still being
    synthesised, so the learner is already looking at it when the voice starts
    — which is how a person shows you something.
    """
    if photo_query:
        sent = False
        try:
            url = await asyncio.wait_for(images.find(photo_query), timeout=settings.companion_timeout_seconds)
        except Exception as exc:
            logger.warning("optional image lookup failed error=%s", type(exc).__name__)
            url = None
        if url:
            try:
                await asyncio.wait_for(bot.send_photo(chat_id, url), timeout=settings.delivery_timeout_seconds)
                sent = True
            except (TelegramAPIError, TimeoutError):
                # Telegram fetches the URL itself and sometimes refuses one.
                logger.info("could not send photo for %r", photo_query)
        if not sent:
            # We only get here having decided a picture was owed, which means
            # the tutor has probably just said one was coming. Saying nothing
            # makes it look broken; owning it turns the miss into the better
            # exercise — they describe it instead.
            with suppress(TelegramAPIError, TimeoutError):
                await asyncio.wait_for(bot.send_message(chat_id, PHOTO_NOT_FOUND),
                                       timeout=settings.delivery_timeout_seconds)

    persona = personas_mod.get(convo.persona_key)
    await send_spoken(
        bot,
        session,
        chat_id=chat_id,
        text=text,
        persona=persona,
        level=user.productive_level,
        caption=text,
        # Every reply is a text they can now take apart word by word.
        reply_markup=reader_kb(turn_id) if turn_id else None,
    )


def _heard(text: str, result: convo_service.TurnResult | None = None) -> str:
    """The transcript line, with the native version hidden under it if there is one.

    Escaped, always. Speech-to-text writes "rock & roll" and "x < y" like any
    other text, and an unescaped ampersand in an HTML message makes Telegram
    reject the edit — which surfaced as the whole turn failing.

    The native version is withheld on a turn that carried feeling: nobody who
    has just said they lost their job should find a grammar note under it.
    """
    line = f"🗣 <i>{html.escape(text, quote=False)}</i>"
    if result is None or result.assessment is None:
        return line
    if wellbeing.read(text).needs_care:
        return line
    better = feedback.native_rewrite(text, result.assessment.rewritten)
    if better:
        line += f"\n✨ Как сказал бы носитель: <tg-spoiler>{html.escape(better, quote=False)}</tg-spoiler>"
    return line


async def _crisis_handled(message: Message, user: User, text: str) -> bool:
    """Stop everything if this is not a language lesson any more.

    Checked in code rather than left to the model, and checked before the model
    is called at all. Everything else in this project that had to work was
    eventually moved out of the prompt for the same reason — a free-tier model
    dropping an instruction is a bug everywhere and unacceptable here.

    The reply is in Russian because it has to land without being parsed, and it
    names no helpline this repository cannot vouch for: a wrong number given to
    someone in that state is worse than none. CRISIS_CONTACT adds the right
    local one.
    """
    if not wellbeing.read(text).crisis:
        return False

    logger.warning("crisis language from user %s — lesson stopped", user.tg_id)
    body = CRISIS_HELP
    if settings.crisis_contact:
        body = f"{body}\n\n{settings.crisis_contact}"
    await message.answer(body)
    return True


# --------------------------------------------------------------------------- #
# Voice — the main path
# --------------------------------------------------------------------------- #


@router.message(F.voice)
async def on_voice(message: Message, session: DbSession, user: User, bot: Bot) -> None:
    voice = message.voice
    assert voice is not None

    # Guard before downloading, with a human refusal rather than a late failure.
    if voice.duration > settings.max_voice_seconds:
        await message.answer(VOICE_TOO_LONG.format(limit=settings.max_voice_seconds))
        return

    row = await recovery.receive(session, user, chat_id=message.chat.id,
        message_id=message.message_id, modality="voice", metadata={
            "file_id": voice.file_id, "unique_id": voice.file_unique_id, "duration": voice.duration})
    await _resume(message, session, user, bot, row)


# --------------------------------------------------------------------------- #
# Photos — the learner shows you something
# --------------------------------------------------------------------------- #


@router.message(F.photo)
async def on_photo(message: Message, session: DbSession, user: User, bot: Bot) -> None:
    """A picture sent the ordinary way: compressed, as a photo."""
    photo = message.photo[-1] if message.photo else None
    if photo is None:
        return
    await _talk_about_photo(
        message, session, user, bot,
        file_id=photo.file_id, size=photo.file_size or 0, mime="image/jpeg",
    )


@router.message(F.document.mime_type.startswith("image/"))
async def on_image_document(
    message: Message, session: DbSession, user: User, bot: Bot
) -> None:
    """A picture sent as a file, which is not an edge case at all.

    Desktop Telegram sends a dragged-in image as a document by default, and
    "send without compression" does the same on every client. Those updates
    carry no `photo` field, so they fell through to the wrong-media handler and
    were answered with "that's a file, not a voice message" — which is why the
    bot looked like it could not see photographs while vision was working
    perfectly.
    """
    document = message.document
    if document is None:
        return
    await _talk_about_photo(
        message, session, user, bot,
        file_id=document.file_id,
        size=document.file_size or 0,
        mime=document.mime_type or "image/jpeg",
    )


async def _talk_about_photo(
    message: Message,
    session: DbSession,
    user: User,
    bot: Bot,
    *,
    file_id: str,
    size: int,
    mime: str,
) -> None:
    """Talk about a picture the learner sent, however they sent it.

    Describing an image is a speaking skill in its own right, and doing it on
    their own photo rather than a stock one is the difference between an
    exercise and a conversation — they already know what is in it and want to
    say something about it.
    """
    if not vision.available():
        # A tutor who cannot see can still ask them to describe it, which is
        # the better exercise anyway. Never a dead end.
        await message.answer(PHOTO_NOT_SUPPORTED)
        return

    # An uncompressed photo off a modern phone is routinely larger than any
    # vision API will take. Said before the download rather than after, and
    # with the one action that fixes it.
    if size and size > settings.max_photo_bytes:
        await message.answer(PHOTO_TOO_BIG.format(mb=size / 1_000_000))
        return

    row = await recovery.receive(session, user, chat_id=message.chat.id,
        message_id=message.message_id, modality="photo", metadata={
            "file_id": file_id, "mime": mime, "caption": (message.caption or "").strip()})
    await _resume(message, session, user, bot, row)


@router.message(F.audio | F.video_note | F.document)
async def on_wrong_media(message: Message) -> None:
    # F.voice does not match an uploaded mp3, and "why doesn't it work when I
    # send a file" is a support ticket waiting to happen.
    await message.answer(SEND_VOICE_NOT_FILE)


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message, session: DbSession, user: User, bot: Bot) -> None:
    text = (message.text or "").strip()
    if not text:
        return

    if await _crisis_handled(message, user, text):
        return

    row = await recovery.receive(session, user, chat_id=message.chat.id,
        message_id=message.message_id, modality="text", transcript=text)
    await _resume(message, session, user, bot, row)


def _recovery_kb(row):
    label = ("Повторить распознавание" if row.modality == "voice" else "Повторить загрузку фото") if row.transcript is None else "Повторить ответ"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=label, callback_data=RecoverCB(record_id=row.id).pack())]])


async def _recovery_notice(status, row):
    if row.transcript is None:
        text = TRANSCRIBE_FAILED if row.modality == "voice" else PHOTO_NOT_READABLE
    elif row.state in ("sending", "unknown"):
        text = ("Не удалось подтвердить отправку ответа. Текст сохранён. "
                "Если ответ уже пришёл, повторять не нужно: кнопка может отправить его ещё раз.")
    else:
        text = "Не получилось ответить. Сообщение сохранено — попробуй ещё раз кнопкой ниже."
    with suppress(TelegramAPIError):
        await status.edit_text(text, reply_markup=_recovery_kb(row))


async def _prepare_input(session, user, bot, row):
    """Download/STT/vision can be retried separately until a transcript is saved."""
    if row.transcript is not None:
        return
    await recovery.check_quota(session, user, row)
    data = json.loads(row.input_json)
    async def download():
        file = await bot.get_file(data["file_id"])
        buffer = await bot.download_file(file.file_path)
        return buffer.read() if buffer is not None else b""
    raw = await asyncio.wait_for(download(), timeout=settings.media_timeout_seconds)
    if row.modality == "voice":
        transcript = await asyncio.wait_for(stt.transcribe(raw,
            filename=f'{data["unique_id"]}.ogg'), timeout=settings.media_timeout_seconds)
        if transcript is None or transcript.is_empty:
            raise ValueError("No intelligible transcript")
        await recovery.save_transcript(session, user, row, transcript.text,
            metrics=fluency.compute(transcript.words, transcript.duration or data["duration"]))
    else:
        description, _, _ = await asyncio.wait_for(vision.describe(raw, mime=data["mime"]),
                                                   timeout=settings.media_timeout_seconds)
        if not description:
            raise ValueError("No image description")
        if data.get("caption"):
            description += f'\n\nThey wrote with it: "{data["caption"]}"'
        await recovery.save_transcript(session, user, row, description)


async def _resume(message, session, user, bot, row, *, explicit=False):
    if row.state == "delivered":
        return
    status = await message.answer(LISTENING if row.modality == "voice" and row.transcript is None else THINKING)
    if not explicit and row.state != "received":
        await _recovery_notice(status, row)
        return
    try:
        await _prepare_input(session, user, bot, row)
    except recovery.QuotaReached:
        await status.edit_text(DAILY_LIMIT_REACHED.format(limit=settings.free_daily_turns))
        return
    except Exception as exc:
        await session.rollback()
        await session.refresh(row)
        await session.refresh(user)
        row.state = "media_failed"
        await session.commit()
        logger.warning("incoming media failed id=%s error=%s", row.id, type(exc).__name__)
        await _recovery_notice(status, row)
        return
    if row.modality != "photo" and await _crisis_handled(message, user, row.transcript):
        row.state = "delivered"
        await session.commit()
        with suppress(TelegramAPIError):
            await status.delete()
        return
    # A retry belongs to the original scene, even after another one was opened.
    convo = await session.get(Session, row.session_id) if row.session_id else await _ensure_session(session, user)
    if convo is None:
        await _recovery_notice(status, row)
        return
    topic = await _topic_of(session, convo)
    try:
        result = await recovery.generate(session, user, row, convo=convo, topic=topic)
    except recovery.QuotaReached:
        await status.edit_text(DAILY_LIMIT_REACHED.format(limit=settings.free_daily_turns))
        return
    except Exception as exc:
        logger.warning("incoming generation failed id=%s error=%s", row.id, type(exc).__name__)
        await _recovery_notice(status, row)
        return
    # Status feedback is optional; its failure cannot prevent the saved reply.
    with suppress(TelegramAPIError):
        shown = _heard(row.transcript, result)
        if row.modality == "voice":
            await status.edit_text(shown)
        elif row.modality == "text" and "tg-spoiler" in shown:
            await status.edit_text(shown.split("\n", 1)[1])
        else:
            await status.delete()
    async def send():
        await _reply(bot, session, chat_id=row.chat_id, convo=convo, user=user,
            text=result.reply, photo_query=result.photo_query, turn_id=result.turn.id)
    delivered = await recovery.deliver(session, user, row, send, explicit=explicit)
    if not delivered:
        # A status may already have been deleted; send a new retry affordance.
        status = await message.answer("Ответ сохранён.")
        await _recovery_notice(status, row)
        return
    # Goal changes were committed with the Turn. Cosmetic scene updates follow
    # confirmed primary delivery once; replay cannot award goals twice.
    try:
        await roleplay.after_turn(bot, chat_id=row.chat_id, convo=convo,
            learner_message_id=row.message_id, goals_met=result.goals_met,
            complete=result.scenario_complete)
    except Exception as exc:
        logger.warning("scene display failed id=%s error=%s", row.id, type(exc).__name__)


@router.callback_query(RecoverCB.filter())
async def retry_turn(query: CallbackQuery, callback_data: RecoverCB,
                     session: DbSession, user: User, bot: Bot) -> None:
    try:
        row = await recovery.authorized(session, user, callback_data.record_id)
    except PermissionError:
        await query.answer("Это сообщение недоступно.", show_alert=True)
        return
    if not isinstance(query.message, Message) or query.message.chat.id != row.chat_id:
        await query.answer("Открой кнопку в исходном чате.", show_alert=True)
        return
    await query.answer("Пробую ещё раз…")
    await _resume(query.message, session, user, bot, row, explicit=True)


# --------------------------------------------------------------------------- #
# Finishing — where the teaching actually happens
# --------------------------------------------------------------------------- #


def _metrics_of(turn: Turn) -> fluency.FluencyMetrics:
    return fluency.FluencyMetrics(
        audio_seconds=turn.audio_seconds or 0.0,
        word_count=turn.word_count or 0,
        words_per_minute=turn.words_per_minute or 0.0,
        articulation_wpm=turn.articulation_wpm or 0.0,
        pause_ratio=turn.pause_ratio or 0.0,
        pause_count=0,
        mid_clause_pauses=turn.mid_clause_pauses or 0,
        mean_run_words=turn.mean_run_words or 0.0,
    )


def _debrief_text(
    convo: Session,
    *,
    turns: int,
    wpm: float | None,
    accuracy: float | None,
    progress_line: str | None,
    findings: list,
) -> str:
    """The debrief, laid out as a card rather than a column of lines.

    The numbers go in one quiet line at the top — they are context, not the
    point. The corrections are the point, so each gets its own quote block.
    A scene's result leads, because finishing one is the thing worth seeing
    first.
    """
    parts = [DEBRIEF_HEADER]

    scenario = scenarios_mod.get(convo.scenario_key)
    if scenario is not None:
        done = len(scenarios_mod.parse_done(convo.goals_done))
        total = len(scenario.goals)
        verdict = "🏆 пройден" if done >= total else f"{done} из {total} целей"
        parts.append(f"{scenario.emoji} {scenario.title_ru} · {verdict}")

    stats = [f"🗣 {turns} {_plural(turns, 'реплика', 'реплики', 'реплик')}"]
    if wpm:
        stats.append(f"⏱ {wpm:.0f} слов/мин")
    if accuracy is not None:
        stats.append(f"🎯 точность {accuracy:.0f}%")
    parts += ["", f"<blockquote>{' · '.join(stats)}</blockquote>"]

    if progress_line:
        parts += [f"📈 {html.escape(progress_line, quote=False)}"]

    parts.append("")
    if findings:
        parts.append("<b>Над чем поработать</b>")
    parts += [feedback.render(findings), "", "<i>📚 Слова из разговора уже в повторении.</i>"]
    return "\n".join(parts)


def _plural(n: int, one: str, few: str, many: str) -> str:
    """1 реплика, 2 реплики, 5 реплик — the fastest way for a Russian interface
    to announce it was written in English is to get this wrong."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


@router.callback_query(FinishCB.filter())
async def finish_from_button(
    query: CallbackQuery, callback_data: FinishCB, session: DbSession, user: User, bot: Bot
) -> None:
    """The "Разбор" button under a finished scene."""
    await query.answer()
    if not isinstance(query.message, Message):
        return
    convo = await SessionRepo(session).active_for(user.id)
    if convo is None or convo.id != callback_data.session_id:
        # A button from a scene that has since been finished or replaced.
        await query.message.answer(NO_ACTIVE_SESSION)
        return
    await _debrief(query.message, session, user, bot)


@router.message(Command("finish"))
async def cmd_finish(message: Message, session: DbSession, user: User, bot: Bot) -> None:
    await _debrief(message, session, user, bot)


async def _debrief(message: Message, session: DbSession, user: User, bot: Bot) -> None:
    repo = SessionRepo(session)
    convo = await repo.active_for(user.id)
    if convo is None:
        await message.answer(NO_ACTIVE_SESSION)
        return

    # A scene's checklist was pinned to keep it in view; it goes with the scene.
    if convo.card_message_id:
        try:
            await bot.unpin_chat_message(message.chat.id, message_id=convo.card_message_id)
        except TelegramAPIError:
            pass

    turns = await repo.history(convo.id, limit=100)
    if len(turns) < MIN_TURNS_FOR_DEBRIEF:
        await memory.refresh(session, user, force=True)
        await repo.finish(convo, summary=None, accuracy=None, wpm=None)
        await message.answer(SESSION_TOO_SHORT)
        return

    status = await message.answer("📝 Собираю разбор…")

    # One query for every error in the session — not one per turn.
    records = list(
        await session.scalars(
            select(ErrorRecord).where(ErrorRecord.turn_id.in_([t.id for t in turns]))
        )
    )
    findings = [
        llm.Finding(
            original_span=r.original_span,
            correction=r.correction,
            category=r.category,  # type: ignore[arg-type]
            severity=r.severity,  # type: ignore[arg-type]
            explanation=r.explanation or "",
        )
        for r in records
    ]

    recent = await ErrorRepo(session).recent_categories(user.id, days=14)
    selected = feedback.select(findings, level=user.productive_level, recent_counts=recent)

    voice_turns = [t for t in turns if t.modality == "voice" and t.words_per_minute and t.audio_seconds]
    wpm = (
        sum(t.words_per_minute or 0.0 for t in voice_turns) / len(voice_turns)
        if voice_turns
        else None
    )
    scored = [t.accuracy_score for t in turns if t.accuracy_score is not None]
    accuracy = sum(scored) / len(scored) if scored else None

    # Weekly progress uses sufficient comparable samples in /progress.
    progress_line = None

    await memory.refresh(session, user, force=True)

    await repo.finish(convo, summary=None, accuracy=accuracy, wpm=wpm)

    from bot.services.analytics import capture
    await capture(session, user, "debrief", str(convo.id))
    await session.commit()
    await status.edit_text(
        _debrief_text(
            convo, turns=len(turns), wpm=wpm, accuracy=accuracy,
            progress_line=progress_line, findings=selected,
        ),
        reply_markup=debrief_kb(),
    )
