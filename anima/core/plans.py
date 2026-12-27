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
_NOT_FORGET_RE = re.compile(r"\b(?:do not|don['\u2019]?t|never|не)\s+(?:forget|забу\w+|забы\w+)\b", re.IGNORECASE)
_REMINDING = "remind reminder tell promise creator нагадати нагадування нагадаю сказати обіцяти творець напомнить напоминание сказать обещать создатель".split()
_PEOPLE = {word: number for number, words in enumerate((
    "he him his він його йому ним нього он его ему него", "her hers she вона її їй нею неї она ее ей ней", "their them they вони їх їм ними них они их им ними",
)) for word in words.split()}
_DAYS = frozenset("""
afternoon evening midday midnight morning night noon today tomorrow tonight monday tuesday wednesday thursday friday saturday sunday
ввечері вдень вечір вечора вночі вранці день зранку завтра ніч обід ранку ранок сьогодні увечері понеділок вівторок середу четвер пятницю суботу неділю
вечером вечера днем завтра ночью сегодня утра утром
""".split())
# What she says of herself around a plan: `Wake up before that and remind him`, `Make sure to`, `nothing else`.
_AROUND = frozenset("""
asleep back certainly definitely else fail nap rest sleep sure wake waking woke
встати іншого іншим назад обовязково поспати прокидаюся прокидаюсь прокинутися прокинутись сон спати точно
встать другого другим никогда ничего обратно обязательно написать поспать проснуться спать
""".split())
# Where one time or one errand ends and the next one begins. The second one can also stand behind a small word: `today and tomorrow`.
_NEXT_RE = re.compile(r"[.!?;,:](?=\s|\Z)|[\n/&+()]|\s[-\u2013\u2014]\s|\b(?:and|as well as|also|then|plus|again|а|и|і|й|та|також|потім|ще|ещё|еще|потом|также|y|e|et|und|dann|luego|puis|poi)\b", re.IGNORECASE)
_BESIDE_A_TIME = frozenset("at about by on in the this of o um am a à las la le den на о об в у до for als as well".split())
# Small words for `recall`, but in a sentence of its own they can make another promise: `Read the contract. Send the contract.`
_SAYS_SOMETHING = frozenset("""
after another answer answered answers away before come find get give goes got keep look made make never no not nothing off put read reads say see send sending sends sent take tell
until write writes written wrote
відповідь відповім відповіси відповісти дай надіслав надіслала надіслати надішли надішлю написав написал написала написати напиши не нема нет ні ніколи нічого ответ ответить ответь
отправь перед подивись после почекай прислал прислала прочитав прочитай прочитала прочитати після скажи сказав сказала
""".split())
_PARTS_OF_THE_DAY = (  # the hours of the night go on after midnight
    (4, 12, "morning вранці зранку ранок ранку утром утра"), (11, 15, "noon midday обід обіду"), (12, 18, "afternoon вдень день днем"),
    (17, 24, "evening tonight ввечері увечері вечір вечора вечером вечера"), (21, 28, "night midnight tonight вночі ніч ночью"))
_NEAR_DAYS = {0: "today сьогодні сегодня hoy heute aujourdhui oggi hoje", 1: "tomorrow завтра manana mañana morgen demain domani amanhã amanha"}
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


def _nearly_at(one: str, other: str) -> bool:
    """Whether two times on the clock are less than half an hour apart: she says `at 15:00`, and her two hours end at 15:04."""
    (hour, minutes), (its_hour, its_minutes) = (map(int, time.split(":")) for time in (one, other))
    return ((hour - its_hour) * 60 + minutes - its_minutes + 30) % 1440 < 60


def _time_marks(plan: str, at: str, named: str, now: str) -> tuple[set[str], set[str], set[str]]:
    """The words that mean the hour of the plan and not the new one, those that mean only the new one, and all that stand for a time. The three times are
    written like `2026-12-28 18:00 EET`. A word of the plan itself says nothing of the new hour in another form either, as `день` of a birthday."""
    from ..memory.recall import word_stems

    try:
        today, *days = (date.fromisoformat(one[:10]) for one in (now, at, named))
    except ValueError:
        return set(), set(), set()
    its, new = (time_words(one) | {one[:10]} | set(_NEAR_DAYS.get((day - today).days, "").split()) | set(_WEEKDAYS[day.weekday()].split()) | {
        word for start, end, words in _PARTS_OF_THE_DAY for word in words.split() if start <= int(one[11:13]) < end or int(one[11:13]) + 24 < end} for one, day in zip((at, named), days))
    clock = time_words(at, named) if _nearly_at(at[11:16], named[11:16]) else set()  # only the day tells them apart
    there = {stem for word in _words(plan) if word > "z" for stem in word_stems(word)}  # but `even if` is no evening
    return its - new - clock, {word for word in new - its - clock - _words(plan) if not there & word_stems(word)}, its | new | _DAYS


def names_two_hours(plan: str, said: str, at: str, named: str, now: str, clock: bool = False) -> bool:
    """`The cake at 15:00 and the bank at 18:00`: whether the hour of the plan stands in a text, and the new one too, exactly or nearly. She has named that
    already if she has said it as a time on the `clock`, but hours can be a habit. In `Say good morning and ask how it went today` neither of them does."""
    its, new, _ = _time_marks(plan, at, named, now)
    words, greeted = _words(said), {word for *_, parts in _PARTS_OF_THE_DAY for word in parts.split()} & _words(plan)
    return bool(words & its) and (clock or bool(words & new and words & its - greeted) or any(
        word not in its and re.fullmatch(r"\d\d?:\d\d", word) and _nearly_at(word, named[11:16]) for word in words))


def meant_for(plan: str, said: str, at: str, named: str, now: str) -> str:
    """`both` for `Remind him of the pill today at 15:00 and tomorrow at 18:00`, `new` if it promises that only for the new hour, or nothing: in `He asked me
    today: remind him of the pill tomorrow at 18:00` the day only stands beside it."""
    from ..memory.recall import word_stems

    its, new, times = _time_marks(plan, at, named, now)
    small, tells = frozenset(times | _BESIDE_A_TIME), {stem for word in _REMINDING for stem in word_stems(word)}
    errand, kinds = own_words(plan, "", small), ""  # P: the promise for the new hour, n: the new hour alone, o: that of the plan, p: the promise without an hour, x: something else
    for part in _NEXT_RE.split(said):
        words, missing = _words(part) - _BESIDE_A_TIME, own_words(plan, part, small)
        # An errand can have an `and` or a comma of its own, as in `the milk and the bread today and tomorrow`. A piece of it is enough if nothing else is said there.
        promise = not missing or missing < errand and not own_words(part, plan, small)
        alone = all(word in times or word in _PEOPLE or word_stems(word) & tells for word in words)  # `today at 15:00`, or `remind him` in front of a list
        if words & new and not words & its:
            kinds += "P" if promise else "n" if alone else "x"
        else:
            kinds += "o" if words & its and not words & new else "p" if promise else "" if alone else "x"
    found = re.search("P|n[op]|[op]n(?!x)", kinds)  # `today: the pill`, but not `the pill tomorrow, today: nothing`
    return "" if not found else "both" if _words(said) & its else "new"


def _another_promise(plan: str, said: str, small: frozenset[str]) -> bool:
    """`Read the contract. Send the contract.`: whether a sentence speaks of the same and wants something else."""
    return any(_words(part) & _SAYS_SOMETHING - _words(plan) and own_words(part, "", small) and all(own_words(one, part) for one in _PARTS_RE.findall(plan))
               for part in _PARTS_RE.findall(said))


def _flat(text: str) -> str:
    return " ".join(re.sub(_HOUR, "", text).casefold().split()).strip(" .!?;")


def _in_order(text: str) -> list[str]:
    from ..memory.recall import _plain  # the memory uses charter.py, which uses this module

    text = re.sub(r"(?<=\d)(\s?[ap])\.\s?m\b", r"\1m", re.sub(r"['\u2019\u02bc]", "", _plain(text)))  # 6 p.m.
    return re.findall(r"20\d\d-\d\d-\d\d|\d+(?:[:.]\d+)+|[^\W_]+", text)  # a day is one word, and 18:30, too


@lru_cache(maxsize=256)
def _words(text: str) -> frozenset[str]:
    return frozenset(_in_order(text))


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


def _has_one_hour(plan: str, known: frozenset[str]) -> bool:
    """`Remind him of the bank. (2026-12-28 18:00 EET) Buy a cake.` has two if she wakes up at 16:00."""
    notes = re.findall(_HOUR, plan)
    return len(notes) < 2 and all(not known or note[12:17] in known for note in notes)


def says_again(plan: str, said: str, known: frozenset[str] = frozenset(), times: tuple[str, ...] = (), clock: bool = False) -> bool:
    """The same, but the text may say more in small words, as in `Next: remind him of the bank, please, as he asked`. All that the plan says stands in it.
    `times` are those that meant_for() wants to know. If she has named the new hour as a time on the `clock`, it may stand in the text as well."""
    from ..memory.recall import FILLERS

    zones = "|".join(re.escape(one[17:]) for one in times if one[17:])
    bare = re.sub(rf"(?<=[\dm.]) (?:{zones})\b", "", said) if zones else said  # `at 18:00 EET`. Only behind a time, as CAT and EAT are words, too
    small = known | FILLERS | _DAYS | _AROUND | (time_words(times[2]) | {times[0][:10]} if times else set())  # `It is 13:00 now.`
    if times and meant_for(plan, bare, *times) not in ("", "new" * clock) or _another_promise(plan, said, small):
        return False
    return restates(plan, said, known) or _has_one_hour(plan, known) and not own_words(plan, said, known) and not own_words(bare, plan, small)


def restates(plan: str, said: str, known: frozenset[str] = frozenset()) -> bool:
    """Whether a text says the plan again, maybe in other words or in another order, and nothing else."""
    return not left_out(plan, said, known) and not left_out(said, plan, known) or (
        _has_one_hour(plan, known) and not own_words(plan, said, known) and not own_words(said, plan, known))
