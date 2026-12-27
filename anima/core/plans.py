"""Comparing plans. A resident has one at a time, a text with one hour, and many models write it anew in each waking: in another order, in other words,
with its time in it, with something new in the middle of it, or without what they have done meanwhile."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date
from functools import lru_cache

_HOUR = r"\(20\d\d-\d\d-\d\d \d\d:\d\d[^()]*\)"  # as with_hour() writes it
_PARTS_RE = re.compile(rf"\S.*?(?:[.!?;](?=\s|\Z)(?:\s*{_HOUR})?|\n|\Z)", re.DOTALL)
# What nearly every plan can say: that she reminds somebody, because he has asked her, and the small words around that, also the commonest of some
# more languages. All others can make the difference between two promises, as in `vitamin C` and `vitamin D`, `read` and `send`, `before` and `after`.
_SAID_ANYWAY = frozenset("""
a about again also am an and are as asked at be by for go going has have i is it its later me must my need needs now of or please remember s should soon still that the then these
this those time to too wanted wants when will
а в для з за зі із й i і ласка мене мені мій мого моєму моя на о об про та треба потрібно у це що щоб я
зараз знову йти коли має маю пізніше піти попросив попросила пора потім просив просила просить також тепер теж хоче хотів хотіла цей ця цього цьому цю ці час ще як
будет и из мне меня мой моего моему надо нужно с со что чтобы это
время должен еще ещё идти как когда позже пойти попросил попросила потом просил просила просит сейчас снова также теперь тоже хотел хотела хочет эта эти этого этот эту
al au aux da das de del dem den der des di die du el en et il im la las le les lo los mi na os que su um un una und une
""".split())
_NOT_FORGET_RE = re.compile(r"\b(?:do not|don['\u2019]?t|не)\s+(?:forget|забу\w+|забы\w+)\b", re.IGNORECASE)
_REMINDING = "remind reminder tell promise creator нагадати нагадування нагадаю сказати обіцяти творець напомнить напоминание сказать обещать создатель".split()
_PEOPLE = {word: number for number, words in enumerate((
    "he him his він його йому ним нього он его ему него", "her hers she вона її їй нею неї она ее ей ней", "their them they вони їх їм ними них они их им ними",
)) for word in words.split()}
_DAYS = frozenset("""
afternoon evening midnight morning night noon today tomorrow tonight monday tuesday wednesday thursday friday saturday sunday
ввечері вдень вечір вечора вночі вранці день зранку завтра ніч обід ранку ранок сьогодні увечері понеділок вівторок середу четвер пятницю суботу неділю
вечером вечера днем завтра ночью сегодня утра утром
""".split())
# Small words for `recall`, but in a plan they can be all that differs: `read and send the contract`, `before and after dinner`, `do not call`.
_SAYS_SOMETHING = frozenset("""
after another answer answered answers away before come find get give goes got keep look made make never no not nothing off put read reads say see send sending sends sent take tell
until write writes written wrote
відповідь відповім відповіси відповісти дай надіслав надіслала надіслати надішли надішлю написав написал написала написати напиши не нема нет ні ніколи нічого ответ ответить ответь
отправь перед подивись после почекай прислал прислала прочитав прочитай прочитала прочитати після скажи сказав сказала
""".split())
_NEAR_DAYS = {0: "today tonight сьогодні сегодня hoy heute aujourdhui oggi hoje", 1: "tomorrow завтра manana mañana morgen demain domani amanhã amanha"}
_WEEKDAYS = ("monday понеділок понедельник", "tuesday вівторок вторник", "wednesday середу среду", "thursday четвер четверг", "friday пятницю пятницу", "saturday суботу субботу", "sunday неділю воскресенье")
_HOURS = [set(words.split()) for words in (
    "twelve дванадцятій двенадцать", "one першій час", "two другій два", "three третій три", "four четвертій четыре", "five пятій пять", "six шостій шесть",
    "seven сьомій семь", "eight восьмій восемь", "nine девятій девять", "ten десятій десять", "eleven одинадцятій одиннадцать")]


def with_hour(part: str, hour: str) -> str:
    """A part of a plan with its hour behind it, if the home has not written one there already."""
    return part if re.search(rf"{_HOUR}\s*\Z", part) else f"{part} ({hour})"


def time_words(*stamps: str, day: bool = False) -> frozenset[str]:
    """How a time like `2026-12-28 18:00 EET` can stand in a sentence: `at 18:00`, `at 6 pm`, `о шостій`. Only beside an hour that is the same for both
    plans the words for the day say nothing new, either."""
    words = {"clock", "pm", "am", "година", "годині", "часов", "часа", "uhr", "heures", "horas", "ore", "godzinie"} | (_DAYS if day else set())
    for stamp in stamps:
        if found := re.search(r"(\d\d):(\d\d)", stamp):
            hour, minutes = int(found[1]), found[2]
            for number in (found[1], str(hour), str(hour % 12 or 12)):
                words |= {f"{number}:{minutes}", f"{number}.{minutes}", f"{number}h{minutes}"} | (
                    {number, f"{number}{'pm' if hour > 11 else 'am'}", f"{number}h"} if minutes == "00" else set())
            words |= _HOURS[hour % 12] if minutes == "00" else set()
    return frozenset(words)


def names_both(plan: str, said: str, at: str, named: str, now: str) -> bool:
    """`Remind him of the pill today at 15:00 and tomorrow at 18:00`: a text with the hour of the plan and the new one in it is no repetition of the plan.
    The three times are written like `2026-12-28 18:00 EET`."""
    try:
        today, *days = (date.fromisoformat(one[:10]) for one in (now, at, named))
    except ValueError:
        return False
    its, new = (time_words(one) | set(_NEAR_DAYS.get((day - today).days, "").split()) | set(_WEEKDAYS[day.weekday()].split()) for one, day in zip((at, named), days))
    here = _words(said)
    return bool(here & (its - new) and (here - _words(plan)) & (new - its))


def _flat(text: str) -> str:
    return " ".join(re.sub(_HOUR, "", text).casefold().split()).strip(" .!?;")


@lru_cache(maxsize=256)
def _words(text: str) -> frozenset[str]:
    from ..memory.recall import _plain  # the memory uses charter.py, which uses this module

    return frozenset(re.findall(r"\d+(?:[:.]\d+)+|[^\W_]+", re.sub(r"['\u2019\u02bc]", "", _plain(text))))  # 18:30 is one word, and not 18 and 30


def own_words(text: str, other: str, known: frozenset[str] = frozenset()) -> set[str]:
    """What a text is about and the other one is not, in whatever form the words stand there. The `known` ones do not count."""
    from ..memory.recall import word_stems

    text, other = (_NOT_FORGET_RE.sub(" ", re.sub(_HOUR, " ", one)) for one in (text, other))
    there = {stem for word in (*_words(other), *_REMINDING) for stem in word_stems(word)}
    people = {_PEOPLE[word] for word in _words(other) if word in _PEOPLE}  # `his mother` and `her mother`, but `him` can also be `the creator`
    mine = _words(text) - known
    return {word for word in mine - _SAID_ANYWAY or mine if (  # `It is time to go.` has no others
        people and _PEOPLE[word] not in people if word in _PEOPLE else not there & word_stems(word))}


def left_out(plan: str, said: str, known: frozenset[str] = frozenset()) -> str:
    """The parts of a plan that another text does not hold for the same hour: in a sentence of its own, maybe in other words or with its time, or else word
    for word. `The meeting` is not kept in `the meeting with Olena`, and what the home has written down for two hours must stand there twice."""
    def parts(text: str) -> list[tuple[str, str]]:
        return [(part, note[0] if (note := re.search(_HOUR, part)) else "") for part in _PARTS_RE.findall(text) if _flat(part)]

    there, times, missing = parts(said), Counter(), []
    rest = list(there)
    for part, note in parts(plan):
        words, its = _flat(part), time_words(note) if note else known
        times[words] += bool(note)
        fits = lambda one: not one[1] or one[1] == note or not note and (not known or one[1][12:17] in known)  # noqa: B023, E731
        if same := next((one for one in rest if fits(one) and not own_words(part, one[0], its) and not own_words(one[0], part, its)), None):
            rest.remove(same)
        elif len(re.findall(rf"(?<!\w){re.escape(words)}(?=\s*(?:[^\w\s]|\Z))", _flat(" ".join(one[0] for one in there if fits(one))))) < max(1, times[words]):
            missing.append(part.strip())
    return " ".join(missing)


def says_more(plan: str, said: str, known: frozenset[str] = frozenset()) -> bool:
    """Whether a text is about a part of the plan and says more of it: `Tell him that he has to go to the bank before it closes.`"""
    return any(own_words(part, "", known) and not own_words(part, said, known) for part in _PARTS_RE.findall(plan))


def says_again(plan: str, said: str, known: frozenset[str] = frozenset(), times: tuple[str, ...] = ()) -> bool:
    """The same, but the text may say more in small words, as in `Next: remind him of the bank, please, as he asked`. All that the plan says stands in it.
    `times` are those that names_both() wants to know."""
    from ..memory.recall import FILLERS

    if times and names_both(plan, said, *times):
        return False
    small = known | FILLERS - _SAYS_SOMETHING | _DAYS
    return restates(plan, said, known) or len(re.findall(_HOUR, plan)) < 2 and not own_words(plan, said, known) and not own_words(said, plan, small)


def restates(plan: str, said: str, known: frozenset[str] = frozenset()) -> bool:
    """Whether a text says the plan again, maybe in other words or in another order, and nothing else."""
    return not left_out(plan, said, known) and not left_out(said, plan, known) or (
        len(re.findall(_HOUR, plan)) < 2 and not own_words(plan, said, known) and not own_words(said, plan, known))
