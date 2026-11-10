from __future__ import annotations

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot import personas as personas_mod
from bot import scenarios as scenarios_mod
from bot.config import settings
from bot.callbacks import (
    DailyHintCB,
    FinishCB,
    GoalCB,
    HintCB,
    MenuCB,
    ScenarioCB,
    LevelCB,
    PersonaCB,
    ReviewCB,
    SettingsCB,
    StyleCB,
    TalkCB,
    TopicCB,
)
from bot.db.models import Topic
from bot.texts import CORRECTION_STYLES, GOALS, LEVEL_HINTS


def reader_kb(turn_id: int) -> InlineKeyboardMarkup:
    """The row under every tutor reply: take it apart, or get a way to answer.

    The reader needs a public HTTPS URL — Telegram refuses a Mini App button
    otherwise, and a refused button takes the whole message with it — so local
    polling runs show only the hint. The hint needs nothing and is always there,
    because "I don't know what to say" is the most common reason a beginner's
    turn never happens.
    """
    kb = InlineKeyboardBuilder()
    base = (settings.public_base_url or "").rstrip("/")
    if base.startswith("https://"):
        kb.button(text="📖 Разобрать", web_app=WebAppInfo(url=f"{base}/app?turn={turn_id}"))
    kb.button(text="💡 Как ответить?", callback_data=HintCB(turn_id=turn_id))
    kb.adjust(2)
    return kb.as_markup()


def opening_kb() -> InlineKeyboardMarkup:
    """Under a conversation's first line, which is not a turn yet: no reader,
    only the hint — the very first reply is where a beginner is most likely to
    freeze. turn_id 0 means "the opening line of the conversation in progress"."""
    kb = InlineKeyboardBuilder()
    kb.button(text="💡 Как ответить?", callback_data=HintCB(turn_id=0))
    return kb.as_markup()


def daily_hint_kb(plan_id: int, kind: str) -> InlineKeyboardMarkup:
    """Bind the hint to this persisted daily prompt, independent of selection."""
    kb = InlineKeyboardBuilder()
    kb.button(text="💡 Как ответить?", callback_data=DailyHintCB(plan_id=plan_id, kind=kind))
    return kb.as_markup()


def review_app_kb() -> InlineKeyboardMarkup | None:
    """The button that opens the know / don't-know app. None without HTTPS."""
    base = (settings.public_base_url or "").rstrip("/")
    if not base.startswith("https://"):
        return None

    kb = InlineKeyboardBuilder()
    kb.button(text="🔁 Повторять слова", web_app=WebAppInfo(url=f"{base}/review"))
    return kb.as_markup()


def level_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for level, hint in LEVEL_HINTS.items():
        kb.button(text=f"{level} — {hint}", callback_data=LevelCB(level=level))
    kb.adjust(1)
    return kb.as_markup()


def persona_kb(level: str) -> InlineKeyboardMarkup:
    """All personas, the ones suited to this level marked and listed first."""
    kb = InlineKeyboardBuilder()
    for persona in personas_mod.suggest_for_level(level):
        mark = "⭐ " if personas_mod.suits(persona, level) else ""
        kb.button(
            text=f"{mark}{persona.emoji} {persona.name} · {persona.accent}",
            callback_data=PersonaCB(key=persona.key),
        )
    kb.adjust(1)
    return kb.as_markup()


def goal_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for key, (emoji, title) in GOALS.items():
        kb.button(text=f"{emoji} {title}", callback_data=GoalCB(key=key))
    kb.adjust(1)
    return kb.as_markup()


def talk_kb(tab: str, *, topics: list[Topic], level: str) -> InlineKeyboardMarkup:
    """One door into speaking, with two tabs behind it.

    A scene and a free chat are the same thing to the person pressing the
    button — "I want to talk" — and two buttons for it read as a riddle. So
    there is one picker; the tabs on top say how, the rows below say what.
    """
    kb = InlineKeyboardBuilder()
    tabs = (("scenes", "🎭 С задачей"), ("topics", "💬 Свободно"))
    kb.row(
        *(
            InlineKeyboardButton(
                text=f"· {label} ·" if key == tab else label,
                callback_data=TalkCB(tab=key).pack(),
            )
            for key, label in tabs
        )
    )
    if tab == "scenes":
        buttons = [
            InlineKeyboardButton(
                text=f"{'⭐ ' if level in s.levels else ''}{s.emoji} {s.title_ru}",
                callback_data=ScenarioCB(key=s.key).pack(),
            )
            for s in scenarios_mod.for_level(level)
        ]
        for i in range(0, len(buttons), 2):
            kb.row(*buttons[i : i + 2])
    else:
        for topic in topics:
            kb.row(
                InlineKeyboardButton(
                    text=f"{topic.emoji} {topic.title_ru}",
                    callback_data=TopicCB(topic_id=topic.id).pack(),
                )
            )
    return kb.as_markup()


def style_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for key, (emoji, title, _) in CORRECTION_STYLES.items():
        kb.button(text=f"{emoji} {title}", callback_data=StyleCB(style=key))
    kb.adjust(3)
    return kb.as_markup()


def settings_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🎭 Собеседник", callback_data=SettingsCB(section="persona"))
    kb.button(text="📈 Уровень", callback_data=SettingsCB(section="level"))
    kb.button(text="🎯 Строгость правок", callback_data=SettingsCB(section="style"))
    kb.button(text="💬 Пиши мне первым", callback_data=SettingsCB(section="companion"))
    kb.button(text="🧠 Память: посмотреть и очистить", callback_data=SettingsCB(section="memory"))
    kb.adjust(1)
    return kb.as_markup()


def review_kb(card_id: int) -> InlineKeyboardMarkup:
    """Four-button SRS grading.

    Labels are deliberately about the experience of recall rather than about
    correctness — "hard" and "easy" are answerable honestly, "did you get it
    right" invites self-flattery and corrupts the schedule.
    """
    kb = InlineKeyboardBuilder()
    kb.button(text="😵 Не помню", callback_data=ReviewCB(card_id=card_id, grade=1))
    kb.button(text="😬 С трудом", callback_data=ReviewCB(card_id=card_id, grade=2))
    kb.button(text="🙂 Норм", callback_data=ReviewCB(card_id=card_id, grade=3))
    kb.button(text="😎 Легко", callback_data=ReviewCB(card_id=card_id, grade=4))
    kb.adjust(2)
    return kb.as_markup()


def show_answer_kb(card_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Показать ответ", callback_data=ReviewCB(card_id=card_id, grade=0))
    return kb.as_markup()


def scenario_done_kb(session_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🏁 Разбор", callback_data=FinishCB(session_id=session_id))
    kb.button(text="🎭 Ещё сценарий", callback_data=TalkCB(tab="scenes"))
    kb.adjust(2)
    return kb.as_markup()


def debrief_kb() -> InlineKeyboardMarkup:
    """What next, under the debrief. The moment right after a conversation is
    when someone is most willing to do one more thing — so offer it."""
    kb = InlineKeyboardBuilder()
    kb.button(text="💬 Ещё поговорить", callback_data=TalkCB(tab="scenes"))
    base = (settings.public_base_url or "").rstrip("/")
    if base.startswith("https://"):
        kb.button(text="🔁 Повторить слова", web_app=WebAppInfo(url=f"{base}/review"))
    kb.adjust(2)
    return kb.as_markup()


# --------------------------------------------------------------------------- #
# The always-visible panel
# --------------------------------------------------------------------------- #

TALK = "💬 Говорить"
WORDS = "🔁 Слова"
FINISH = "🏁 Закончить"
MORE = "☰ Ещё"


def main_kb() -> ReplyKeyboardMarkup:
    """Four buttons that sit above the message field and never go away.

    The Menu button beside the field now opens the home screen, and Telegram
    gives that place to one thing only: a web app *or* the command list. So the
    commands moved here — start talking, review words, and finish for the
    debrief as buttons, the rest one tap behind "Ещё". Scenes are not a button
    of their own: they are a tab inside "Говорить", because to the person
    pressing it both mean "I want to talk". One row, so a voice-first bot does not lose its
    screen to a keyboard; and it can still be folded away with the icon
    Telegram puts beside the field.
    """
    return ReplyKeyboardMarkup(
        keyboard=[[
            KeyboardButton(text=TALK),
            KeyboardButton(text=WORDS),
            KeyboardButton(text=FINISH),
            KeyboardButton(text=MORE),
        ]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Скажи что-нибудь голосом 🎙",
    )


def more_kb() -> InlineKeyboardMarkup:
    """Everything else, as buttons with words instead of slash commands."""
    kb = InlineKeyboardBuilder()
    for action, label in (
        ("today", "📅 План на сегодня"),
        ("progress", "📊 Мой прогресс"),
        ("mistakes", "📉 Мои ошибки"),
        ("settings", "⚙️ Настройки"),
        ("photo", "🖼 Попросить картинку"),
        ("help", "❓ Как это работает"),
        ("diag", "🔧 Если что-то сломалось"),
    ):
        kb.button(text=label, callback_data=MenuCB(action=action))
    kb.adjust(2)
    return kb.as_markup()
