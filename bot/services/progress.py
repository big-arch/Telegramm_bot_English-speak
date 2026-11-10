"""Local-calendar comparisons with assessed-word denominators and measured voice speed."""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import re

from sqlalchemy import select

from bot.db.models import ErrorRecord, Turn
from bot.services.feedback import CATEGORY_RU
from bot.services.companion_time import local_day, utc, zone

WORDS = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", re.UNICODE)


def word_count(text):
    return len(WORDS.findall(text))


@dataclass
class Period:
    start: str
    end: str
    turns: int = 0
    active_days: int = 0
    words: int = 0
    valid_turns: int = 0
    assessed_words: int = 0
    errors: int = 0
    wpm: float | None = None
    voice_turns: int = 0
    categories: dict[str, int] = field(default_factory=dict)

    @property
    def mean_words(self):
        return self.words/self.turns if self.turns else 0

    @property
    def errors_per_100_words(self):
        return 100*self.errors/self.assessed_words if self.assessed_words else None


@dataclass
class Snapshot:
    current: Period
    previous: Period
    timezone_name: str

    @property
    def comparable(self):
        return self.current.valid_turns >= 5 and self.previous.valid_turns >= 5


def _period(rows, start, end, user, errors):
    p = Period(start.isoformat(), end.isoformat())
    days = set()
    speech_words = speech_seconds = 0
    for t in rows:
        day = date.fromisoformat(local_day(user,t.created_at))
        if not start <= day <= end or t.modality not in ('text','voice') or not t.user_text.strip():
            continue
        words = t.word_count if t.word_count is not None and t.word_count > 0 else word_count(t.user_text)
        if not words:
            continue
        p.turns += 1
        p.words += words
        days.add(day)
        if t.accuracy_score is not None:
            p.valid_turns += 1
            p.assessed_words += words
            p.errors += t.error_count
            for category in errors.get(t.id, []):
                p.categories[category] = p.categories.get(category, 0)+1
        if (t.modality == 'voice' and t.words_per_minute is not None and t.words_per_minute > 0
                and t.audio_seconds and t.audio_seconds > 0 and t.word_count and t.word_count > 0):
            speech_words += t.word_count
            speech_seconds += t.audio_seconds
            p.voice_turns += 1
    p.active_days = len(days)
    p.wpm = 60*speech_words/speech_seconds if speech_seconds else None
    return p


async def snapshot(db,user,*,now=None):
    now = utc(now)
    today = date.fromisoformat(local_day(user,now))
    start = today-timedelta(days=13)
    lower = utc(datetime.combine(start,time.min,zone(user.timezone)))
    rows = list(await db.scalars(select(Turn).where(Turn.user_id==user.id,
        Turn.created_at>=lower, Turn.created_at<=now)))
    errors = {}
    for turn_id, category in await db.execute(select(ErrorRecord.turn_id, ErrorRecord.category).where(
            ErrorRecord.user_id == user.id, ErrorRecord.turn_id.in_([t.id for t in rows]))):
        errors.setdefault(turn_id, []).append(category)
    return Snapshot(_period(rows,today-timedelta(days=6),today,user,errors),
        _period(rows,start,today-timedelta(days=7),user,errors),user.timezone)


def render(data, *, categories=False):
    c,p = data.current,data.previous
    lines = [f'📊 <b>Практика · {data.timezone_name}</b>',
        f'Сейчас: {c.start} — {c.end}', f'Предыдущие 7 дней: {p.start} — {p.end}']
    if data.comparable:
        lines += ['', '<b>Предыдущие → текущие 7 дней</b>',
            f'Дни практики: {p.active_days} → {c.active_days}',
            f'Реплики: {p.turns} → {c.turns}', f'Слова: {p.words} → {c.words}',
            f'Средняя длина ответа: {p.mean_words:.1f} → {c.mean_words:.1f} слов',
            f'Ошибки на 100 оценённых слов: {p.errors_per_100_words:.1f} → {c.errors_per_100_words:.1f}',
            f'Оценено реплик: {p.valid_turns} → {c.valid_turns}']
    else:
        lines += ['', f'За текущие 7 дней: {c.turns} реплик · {c.words} слов · {c.active_days} дней практики.',
            f'Средняя длина ответа: {c.mean_words:.1f} слов.',
            f'Для сравнения нужен минимум 5 оценённых реплик в каждом периоде (сейчас {c.valid_turns}, раньше {p.valid_turns}).']
        if c.errors_per_100_words is not None:
            lines.append(f'Ошибки на 100 оценённых слов: {c.errors_per_100_words:.1f}.')
    if categories:
        names = sorted(set(c.categories)|set(p.categories),
            key=lambda name: c.categories.get(name,0)+p.categories.get(name,0), reverse=True)[:5]
        if names and c.assessed_words:
            lines += ['', '<b>Категории · ошибок на 100 оценённых слов</b>']
            for category in names:
                current = 100*c.categories.get(category,0)/c.assessed_words
                previous = 100*p.categories.get(category,0)/p.assessed_words if p.assessed_words else None
                value = f'{previous:.1f} → {current:.1f}' if data.comparable else f'{current:.1f}'
                lines.append(f'{CATEGORY_RU.get(category,category)}: {value}')
        else:
            lines.append('Пока нет оценённых ошибок по категориям в этих периодах.')
    if c.wpm is not None:
        if data.comparable and c.voice_turns>=5 and p.voice_turns>=5:
            lines.append(f'Темп голоса: {p.wpm:.0f} → {c.wpm:.0f} слов/мин.')
        else:
            lines.append(f'Измеренный темп голоса сейчас: {c.wpm:.0f} слов/мин ({c.voice_turns} реплик); для сравнения темпа нужно 5 голосовых в каждом периоде.')
    else:
        lines.append('Темп голоса: пока нет реплик с измеренными таймкодами.')
    lines.append('<i>Частота ошибок зависит от сложности речи. Эти числа описывают практику, а не доказывают рост уровня.</i>')
    return '\n'.join(lines)
