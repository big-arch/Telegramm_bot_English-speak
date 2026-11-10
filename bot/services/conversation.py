"""Orchestrates one conversational turn.

The shape that matters: the partner call and the assessor call run
**concurrently**. The learner waits for the slower of the two rather than their
sum, and if the assessor fails the conversation still continues — feedback is a
nicety, a reply is the product.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession as DbSession

from bot.config import settings
from bot import personas as personas_mod
from bot import scenarios as scenarios_mod
from bot.db.models import ErrorRecord, Session, Topic, Turn, User
from bot.db.repositories import CardRepo, ErrorRepo, SessionRepo, TurnRepo, UsageRepo
from bot.services import daily, images, llm, memory, proactive, roleplay, vision, wellbeing
from bot.services.companion_time import utc
from bot.services.backends import Usage
from bot.services.fluency import FluencyMetrics

logger = logging.getLogger(__name__)

HISTORY_TURNS = 12


@dataclass
class TurnResult:
    reply: str
    turn: Turn
    assessment: llm.Assessment | None
    # What the tutor wants to show, if anything. Resolved to a picture by the
    # handler, which owns sending.
    photo_query: str | None = None
    # Role-play: goals this turn achieved, and whether that finished the scene.
    goals_met: tuple[int, ...] = ()
    scenario_complete: bool = False


def _build_history(convo: Session, past: list[Turn], current_text: str, *, initiatives=None) -> list[dict]:
    """Merge delivered assistant events with real exchanges chronologically.

    Existing topic openers retain their legacy shape. An initiative never
    manufactures a learner utterance; the LLM adapter handles leading context.
    """
    history: list[dict] = []

    if convo.opening_line:
        # A truthful stand-in so the opener can sit in the assistant slot.
        history.append({"role": "user", "content": "Let's start."})
        history.append({"role": "assistant", "content": convo.opening_line})

    events = [(utc(turn.created_at), 0, turn.id, turn) for turn in past]
    events += [(utc(row.sent_at), 1, row.id, row) for row in initiatives or []]
    # Shared chronology budget: an assistant-only initiative costs one message,
    # a complete learner exchange costs two. Always retain the newest event,
    # including the initiative a current user message may be answering.
    retained = []
    budget = HISTORY_TURNS * 2
    for event in sorted(events, key=lambda item: item[:3], reverse=True):
        cost = 2 if event[1] == 0 else 1
        if cost > budget:
            break
        retained.append(event)
        budget -= cost
    if len(retained) < len(events) or budget < 2:
        history = []  # an old topic opener must not outlive its discarded replies
    for _, kind, _, event in reversed(retained):
        if kind == 0 and event.user_text:
            history.append({"role": "user", "content": event.user_text})
            history.append({"role": "assistant", "content": event.assistant_text})
        elif kind == 1 and event.text:
            history.append({"role": "assistant", "content": event.text})

    history.append({"role": "user", "content": current_text})
    return history


async def process_turn(
    db: DbSession,
    *,
    user: User,
    convo: Session,
    topic: Topic | None,
    text: str,
    modality: str,
    metrics: FluencyMetrics | None = None,
    photo_description: str | None = None,
    image_file_id: str | None = None,
    incoming=None,
) -> TurnResult:
    """One exchange.

    `photo_description` marks the turn as the learner showing a picture rather
    than saying something. The description goes into the history as context,
    and the assessor is skipped — grading the model's own description as if the
    learner had produced it would invent errors they never made.
    """
    persona = personas_mod.get(convo.persona_key)
    is_photo = photo_description is not None

    session_repo = SessionRepo(db)
    error_repo = ErrorRepo(db)

    past = await session_repo.history(convo.id, limit=HISTORY_TURNS)
    current = vision.as_history_note(photo_description) if is_photo else text
    history = _build_history(convo, past, current, initiatives=await proactive.history(db, convo.id))

    recent = await error_repo.recent_categories(user.id)
    weak = [category for category, _ in recent.most_common(3)]

    # How they are, not just what they said. A partner who answers "I lost my
    # job" with a grammar note is the reason people stop opening the app.
    care = wellbeing.guidance(wellbeing.read(text)) if not is_photo else ""

    # A scene replaces the topic's goal: the partner is told who to be and
    # what the learner still has to manage, and the checker runs beside it.
    scenario = scenarios_mod.get(convo.scenario_key)
    done = scenarios_mod.parse_done(convo.goals_done)
    goal = roleplay.partner_brief(scenario, done) if scenario else (
        topic.goal_prompt if topic else None
    )

    selection = json.loads(incoming.input_json).get('daily_selection') if incoming is not None else None
    if not scenario:
        if incoming is not None:
            # Intake captured the original daily task (including explicit none).
            # Do not teach a newly selected task using an earlier utterance.
            goal = selection['prompt'] if selection else goal
        else:
            goal = await daily.context(db, user, convo) or goal

    reply_task = llm.tutor_reply(
        history=history,
        persona_character=persona.character,
        persona_accent=persona.accent,
        level=user.productive_level,
        correction_style=user.correction_style,
        memory=await memory.context(db, user),
        weak_categories=weak,
        topic_goal=goal,
        care=care,
    )

    reply_task = asyncio.wait_for(reply_task, timeout=settings.turn_timeout_seconds)

    async def optional(call, fallback):
        try:
            return await asyncio.wait_for(call, timeout=settings.turn_timeout_seconds)
        except Exception as exc:
            logger.warning("optional turn provider failed error=%s", type(exc).__name__)
            return fallback

    async def _no_goals() -> set[int]:
        return set()

    goals_task = (
        optional(roleplay.check_goals(
            scenario, done,
            partner_line=(past[-1].assistant_text if past else convo.opening_line) or "",
            utterance=text,
        ), set())
        if scenario and not is_photo
        else _no_goals()
    )

    async def together(*calls):
        tasks = [asyncio.create_task(call) for call in calls]
        try:
            return await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    if is_photo:
        # Nothing the learner said, so nothing to assess. Running the assessor
        # on the model's own description would manufacture errors they never
        # made and put them in their history.
        (reply, reply_usage), newly_met = await together(reply_task, goals_task)
        assessment, assess_usage = None, Usage()
    else:
        assess_task = optional(llm.assess(
            utterance=text,
            level=user.productive_level,
            modality=modality,
            recent_categories=weak,
        ), (None, Usage()))
        (reply, reply_usage), (assessment, assess_usage), newly_met = await together(
            reply_task, assess_task, goals_task
        )

    scenario_complete = False
    if scenario and newly_met:
        done |= newly_met
        convo.goals_done = scenarios_mod.format_done(done)
        scenario_complete = len(done) >= len(scenario.goals)

    # Strip the show-marker before anything stores or speaks the reply: a
    # synthesiser reading "bracket show colon brooklyn bridge" out loud is
    # worse than no picture at all.
    reply, photo_query = images.extract_request(reply)
    if photo_query is None:
        # The tutor wrote "here's a picture of X" and forgot the marker. The
        # promise is already made to the learner, so it is the promise that
        # decides, not whether the model remembered its instructions.
        photo_query = images.detect_promise(reply)
    if photo_query is None and not is_photo:
        # Nor did it acknowledge an outright request. Smaller models drop
        # instructions from deep inside a long system prompt, so the learner's
        # own words are honoured from code rather than left to compliance.
        photo_query = images.detect_request(text)
    if photo_query is not None and not images.allowed(photo_query):
        # Refused subjects go quiet rather than apologetic: the tutor's own
        # words have already declined, and "I couldn't find that photo" would
        # reframe a boundary as a failed search.
        photo_query = None

    turn = Turn(
        session_id=convo.id,
        user_id=user.id,
        created_at=utc(),
        modality=modality,
        image_file_id=image_file_id,
        user_text=f"[photo] {photo_description}" if is_photo else text,
        assistant_text=reply,
        error_count=len(assessment.findings) if assessment else 0,
        estimated_level=assessment.estimated_level if assessment else None,
        lexical_range=assessment.lexical_range if assessment else None,
        grammatical_range=assessment.grammatical_range if assessment else None,
        accuracy_score=assessment.accuracy if assessment else None,
    )
    if metrics is not None:
        for column, value in metrics.as_columns().items():
            setattr(turn, column, value)

    if not is_photo and turn.word_count is None:
        from bot.services.progress import word_count
        turn.word_count = word_count(text)
    await TurnRepo(db).add(turn)
    if incoming is None:
        await daily.record_turn(db, user, turn)
    else:
        await daily.record_turn(db, user, turn, selection=selection)

    if assessment is not None:
        await error_repo.add_many(
            [
                ErrorRecord(
                    user_id=user.id,
                    turn_id=turn.id,
                    category=finding.category,
                    severity=finding.severity,
                    original_span=finding.original_span,
                    correction=finding.correction,
                    explanation=finding.explanation,
                )
                for finding in assessment.findings
            ]
        )
        # Words met in a real conversation make better cards than a word list.
        if assessment.new_words:
            await CardRepo(db).add_from_conversation(
                user_id=user.id,
                lemmas=assessment.new_words,
                session_id=convo.id,
                cefr=user.productive_level,
            )

    convo.turn_count += 1
    if modality == "voice":
        convo.voice_turn_count += 1

    _nudge_level(user, assessment)

    if not is_photo and text.strip():
        await proactive.note_reply(db, user)
        await daily.update_completion(db, user)

    await UsageRepo(db).bump(
        user_id=user.id,
        day=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        voice_turns=1 if modality == "voice" else 0,
        text_turns=1 if modality == "text" else 0,
        audio_seconds=metrics.audio_seconds if metrics else 0.0,
        tts_characters=len(reply),
        llm_in=reply_usage.input_tokens + assess_usage.input_tokens,
        llm_out=reply_usage.output_tokens + assess_usage.output_tokens,
    )

    result = TurnResult(reply=reply, turn=turn, assessment=assessment,
                        photo_query=photo_query, goals_met=tuple(sorted(newly_met)),
                        scenario_complete=scenario_complete)
    if incoming is not None:
        from bot.services.recovery import save_result
        save_result(incoming, result)

    # One commit per unit of work: the turn, its errors, its cards and the
    # counters land together or not at all.
    await db.commit()

    # The existing worker processes five-turn/idle batches. Extraction must
    # never hold up an already generated primary reply.
    return result


_LEVELS = ["A1", "A2", "B1", "B2", "C1", "C2"]


def _nudge_level(user: User, assessment: llm.Assessment | None) -> None:
    """Move the level estimate slowly, on evidence.

    One utterance is noisy. A moving average over many turns is not, and it lets
    progress be visible *between* bands — sitting on "A2" for three months is
    what makes people quit.
    """
    if assessment is None:
        return

    try:
        observed = _LEVELS.index(assessment.estimated_level)
    except ValueError:
        return

    observed_score = observed * 20 + 10
    user.level_score = round(user.level_score * 0.92 + observed_score * 0.08, 2)
    band = min(int(user.level_score // 20), len(_LEVELS) - 1)
    user.productive_level = _LEVELS[band]
    # Receptive runs about a band ahead; content selection uses this.
    user.receptive_level = _LEVELS[min(band + 1, len(_LEVELS) - 1)]
