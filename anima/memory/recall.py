"""Hybrid associative memory engine.

Combines SQLite FTS5 lexical matching with multilingual character 3-gram + word
TF-IDF cosine similarity (works across Ukrainian, English, Spanish, Russian, and
mixed-language conversations with zero external dependencies).
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Callable

from ..core.being import POSITION_HISTORY, one_key
from ..store import Store, utc_now
from .embeddings import EmbeddingClient, _cosine_with_norm

log = logging.getLogger("anima.memory")

_WORD_RE = re.compile(r"[^\W_]{2,}", re.UNICODE)
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|]+)(?:\|[^\[\]]+)?\]\]")
_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


def extract_wikilinks(text: str) -> list[str]:
    """Extract unique [[Note Title]] targets (supporting [[Note Title|alias]]), ignoring code spans."""
    cleaned = _INLINE_CODE_RE.sub(" ", _FENCED_CODE_RE.sub(" ", str(text or "")))
    seen: set[str] = set()
    out: list[str] = []
    for raw in _WIKILINK_RE.findall(cleaned):
        title = raw.strip()
        if title and one_key(title) not in seen:
            seen.add(one_key(title))
            out.append(title)
    return out


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _recency_reinforcement_factor(
    created_at: str | None,
    last_accessed: str | None,
    access_count: int,
    importance: int,
    now_utc: datetime | None = None,
) -> float:
    """Zero-LLM Ebbinghaus-style recency + reinforcement factor in [0.65, 1.00].

    Frequently accessed and higher-importance memories decay much slower;
    the 0.65 floor guarantees exact older matches remain findable when queried.
    """
    now = now_utc or datetime.now(timezone.utc)
    dt_c = _parse_iso(created_at)
    dt_a = _parse_iso(last_accessed)
    ref = max([d for d in (dt_c, dt_a) if d is not None], default=None)
    if ref is None:
        return 1.0
    age_days = max(0.0, (now - ref).total_seconds() / 86400.0)
    imp = max(1, min(5, int(importance or 3)))
    acc = max(0, int(access_count or 0))
    half_life = (21.0 + 14.0 * imp) * (1.0 + 0.35 * math.log1p(acc))
    return 0.65 + 0.35 * (0.5 ** (age_days / half_life))


_SOURCE_RANK = {"memory": 0, "note": 1, "position": 2, "mental_model": 3}


def _tokenize_hybrid(text: str, weigh: Callable[[str], float] = lambda word: 1) -> Counter[str]:
    """Produce a weighted bag of lowercased words + character 3-grams for inflection tolerance."""
    words = _WORD_RE.findall(_plain(text))
    counts: Counter[str] = Counter()
    for w in words:
        weight = weigh(w)
        counts[f"w:{w}"] += 2 * weight
        if len(w) >= 4:
            for i in range(len(w) - 2):
                counts[f"g:{w[i:i + 3]}"] += weight
    return counts


def _cosine(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    shared = set(a.keys()) & set(b.keys())
    if not shared:
        return 0.0
    dot = sum(a[k] * b[k] for k in shared)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


# Words that say nothing about what a text is about: English, Ukrainian and Russian ones.
FILLERS = frozenset("""
a about after again all also always am an and another answer answered answers any anything are as asked at away be because been before being between but by
came can come could did do does doing don done during each even ever every everything find first for from get give go goes going good got great had has have
he hello her here hey hi him his how however if in into is it its just keep know last let like little long look made make many maybe me might more morning
most much must my need never new next night no not nothing now of off often ok old on once one only or other our out over own perhaps please put read
reads really remember right said same say see send sending sends sent she should since so some something soon still such take tell than thank thanks that the
their them then there these they thing things think this those though through time to today together tomorrow too two under until up us use very want was way
we well went were what when where whether which while who whose why will with without would write writes written wrote yes yesterday yet you your
або але без би бо був буде будемо будеш буду будь була були було бути вам вас ваш ваша ваше ваші ввечері вже ви від відповідь відповім відповіси відповісти
він вона вони воно все всі всього всю вся вчора га да давай де день дещо для до добре добрий доброго довгий дуже думаєш думаю дякую є ж жодного з за завжди
завтра зараз звідки зі знаєш знаю знову із її їй їм їх й його йому йти каже кажи кого когось коли кому краще кращий ласка ледве лише мабуть мав має маємо маєш
маю мене мені ми міг мій могла моє моєї може можемо можеш можна можу мої мою моя на навіть над надіслав надіслала надіслати надішли надішлю нам написав
написала написати напиши нас наш наша наше наші не нема ні ніж ніколи ніч нічого нова нове новий новим нових нові новій нову о об один одна одне ось от пам
перед під після по подивись поки потім потрібно почекай при привіт про просто прочитав прочитай прочитала прочитати раз разом ранку саме свій свого своє свої
свою своя себе скажи сказав сказала скільки собі стара старе старий старі сьогодні сюди та так така таке такий також там твій твого твоє твої твоя те тебе
тепер ти тим тих тільки то тобі того тоді тож той тому треба трохи тут у усе усі учора хай хіба хоч хочеш хочу хто хтось це цей цим цих ці цього цьому цю ця
час чи чого чому ще що щоб щось я як яка яке який якийсь яким які якого якої якщо ятаєш
без был была были было быть вас ваш вот время все всё вчера где даже для если есть еще ещё завтра здесь или их как какая какие какой когда которая которые
который кто меня мне может можешь можно мой моя надо написал написала напиши нас наш него нет новая новое новую новые новый нужно она они оно ответ ответить
ответь отправь очень пожалуйста помнишь после потом почему привет прислал прислала прочитай себя сегодня сейчас скажи снова спасибо старая старое старую
старые старый так также там тебе тебя теперь тоже только тут хорошо хочу чего чем что чтобы эти это этого этой этом этот эту
""".split())
# Those of them that say something in a short question: `Will birthday`, `New Year`, `Нова пошта`.
_ALSO_NAMES = frozenset("little long will new old нова нове новий новим нових нові новій нову стара старе старий старі "
                        "новая новое новую новые новый старая старое старую старые старый".split())
# Those of them that somebody may ask for in another form. The others only look like forms of something: not and notes, від and вода.
_NOUNS = frozenset("answer answers morning night thing things time way відповідь день ніч раз ранку час ответ".split()) | {word for word in _ALSO_NAMES if word > "z"}
# From here on stand the scripts that the indexes do not cut into words, as Chinese, or cut into single letters, as Hindi. And the emoji that
# are younger than the tables of SQLite, which takes them for letters.
_UNCUT = "\u0590"
# Without those from Thai on: where no spaces part the words, they cut a sentence into pieces that are found one by one.
_VOWEL_SIGNS = "".join(sign for sign in map(chr, range(0x300, 0xE00)) if unicodedata.category(sign) in ("Mn", "Mc"))
# A word with stress marks, and not with the apostrophe that counts as a letter, or whatever stands together in one of the other scripts.
_TOKEN_RE = re.compile(rf"(?:[^\W_\u02bc{_UNCUT}-\U0010ffff][\u0300-\u036f]*){{2,}}|(?:[^\W_\0-\u058f][{_VOWEL_SIGNS}]*)+")
_MARKS_RE = re.compile(r"[\u0300-\u036f]")
# For the indexes of memories and notes the apostrophe U+02BC is a letter, and пʼятниця is one word.
_APOSTROPHE_RE = re.compile(r"([а-яіїєґ]{1,12})['’\u02bc]([яюєї][а-яіїєґ]+)")
_LATIN = {n: unicodedata.normalize("NFD", chr(n))[0] for n in (*range(0xC0, 0x250), *range(0x1E00, 0x1F00))}
_ACCENT_RE = re.compile(r"[\u00c0-\u024f\u1e00-\u1eff]")
# A Ukrainian or Russian ending: a vowel or two and what may follow them.
_ENDING_RE = re.compile(r"(?:[оуюіїеє]в)?[ьаеєиіїоуюяыэё]{1,2}(?:[ймхвшлт]|ть|м[иоуа]|го|т[ие]|л[аио]|ві)?(?:с[ья])?|й")
# English endings, with what the word may have in their place: cities and city, moving and move.
_ENGLISH_ENDINGS = {"s": ("",), "es": ("",), "ies": ("y",), "ed": ("", "e"), "ied": ("y",), "ing": ("", "e"), "ings": ("", "e"),
                    "en": ("", "e"), "ren": ("",), "ly": ("",)}
_CYRILLIC_CONSONANTS = "бвгґджзйклмнпрстфхцчшщ"
_BEFORE_I = {"к": "ц", "г": "з", "х": "с"}  # коробка and коробці, книга and книзі


def _plain(text: str) -> str:
    """The text as the FTS5 indexes see it: in lower case, Latin letters without accents, σ also at the end of a Greek word. Every letter keeps its
    place. Most people write е for ё."""
    return (text.translate(_LATIN) if _ACCENT_RE.search(text) else text).lower().replace("ё", "е").replace("ς", "σ")


@lru_cache(maxsize=8192)
def word_stems(word: str) -> frozenset[str]:
    """What is left of a word without each ending that it may have. Two words that share one of these are forms of the same word."""
    stems = set()
    for end in range(max(2 if len(word) < 5 and word[0] > "z" else 3, len(word) - 8), len(word) + 1):  # no ending is longer
        stem, ending = word[:end], word[end:]
        last_vowel = end > 4 and len(ending) == 1 and ending in "aeiouy"  # of a longer word: faktura and faktury
        if ending and not last_vowel and ending not in _ENGLISH_ENDINGS and not _ENDING_RE.fullmatch(ending):
            continue
        instead = _ENGLISH_ENDINGS.get(ending, ("",))
        if stem[-1] == stem[-2] and (stem[-1] in "bdgmnpt" + _CYRILLIC_CONSONANTS or end > 5 and stem[-1].isalpha()):
            stem = stem[:-1]  # running, ніччю
            instead = instead if ending == "en" else ("",)  # written, but not planning and plane
        if len(stem) > 2 and stem[-1] in _CYRILLIC_CONSONANTS and stem[-2] in "іїоеє":
            stem = stem[:-2] + stem[-1]  # кіт and кота, Київ and Києва, ранок and ранку
        elif stem.endswith("ост"):
            stem = stem[:-3] + "іст"  # вартість and вартості
        if ending == "і":
            stems.update(stem[:-1] + hard for hard, soft in _BEFORE_I.items() if stem[-1] == soft)  # донька and доньці
        if stem.endswith("ьц"):
            stem = stem[:-2] + "ц"  # палець and пальці
        stems.update(stem + more for more in instead)
    return frozenset(stems or {word})


# A price or a telephone number stands in groups in one place and as one in the other: 15 000, 1,250, 067 123-45-67. But 2026-12-27 is a day.
_BETWEEN = " \u00a0\u202f.,'()-"
_GROUPS_RE = re.compile(r"(?<![\w.,:/-])(?:(?!(?:\d\d[ \u00a0\u202f.-])?\d{3}(?:[ \u00a0\u202f.-]\d{3})(?:[ \u00a0\u202f.-]\d\d){2}(?![.\d]))"  # not of 067 123 45 67
                        r"\d{1,3}(?:[ \u00a0\u202f.,']\d{3})+|\+?\(?\d[\d()\u00a0\u202f .-]{7,18}\d)(?![\w:/-])")


# 27.12.2026 18.00, 2026.12.27 and 2024 2025 2026, but not 06.12.34.56.78, which is how the French write a telephone number.
_BEGINS_WITH_A_DAY_RE = re.compile(r"(?:0?[1-9]|[12]\d|3[01])([ .-])(?:0?[1-9]|1[0-2])\1(?:(?:19|20)\d\d(?!\d)|\d\d(?!\d|\1\d))"
                                   r"|(?:19|20)\d\d[ .-](?:0?[1-9]|1[0-2])[ .-]\d\d?(?!\d)|(?:(?:19|20)\d\d[ .-]*)+\Z")


def _as_one(found: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", found[0])
    if _BEGINS_WITH_A_DAY_RE.match(found[0]):
        return found[0]
    return digits if len(digits) > 8 or re.fullmatch(r"\d{1,3}(?:\D\d{3})+", found[0]) else found[0]


@lru_cache(maxsize=256)
def _in_groups(number: str) -> re.Pattern[str]:
    """The same number as somebody else may write it. Of a telephone number the last nine digits count, as the country can be missing."""
    if len(number) > 8:
        return re.compile(rf"[{re.escape(_BETWEEN)}]{{0,3}}".join(number[-9:]) + r"(?!\d)")
    return re.compile(r"(?<!\d)" + rf"[{re.escape(_BETWEEN)}]?".join(re.findall(r"^\d{1,3}(?=(?:\d{3})*$)|\d{3}", number))
                      + r"(?!\d|[ \u00a0\u202f.,']\d{3}(?!\d))")  # 1 250.00 is this number, and 1 250 000 is another one


def _squeezed(column: str) -> str:
    """In SQL, without what can stand between the digits of a number."""
    for sign in _BETWEEN:
        column = f"replace({column}, char({ord(sign)}), '')"
    return column


def question_words(text: str) -> list[str]:
    """The different words of a text, as the indexes know them."""
    return list(dict.fromkeys(_MARKS_RE.sub("", token) for token in _TOKEN_RE.findall(_plain(text))))


class Question:
    """What a text is about: its words without the fillers, to be found in any form in another text."""

    def __init__(self, text: str) -> None:
        text = _GROUPS_RE.sub(_as_one, text)
        words = [word[:40] for word in question_words(text)]
        self.texts: Counter[str] = Counter()  # in how many texts each word stands, as far as they have been searched
        self._before = {word[:40]: before for before, word in _APOSTROPHE_RE.findall(_plain(text))}
        self.words: list[str] = []
        self._word_of: dict[str, str] = {}
        for word in sorted([w for w in words if w not in FILLERS or len(words) < 4 and w in _ALSO_NAMES][:100] or words[:40], key=len, reverse=True):
            if len(self.words) < 60 and not self.word_for(word):
                self.words.append(word)
                self._word_of.update(dict.fromkeys(word_stems(word), word))
        self._initials = {word[0] for word in self.words}
        self.numbers = {word: _in_groups(word) for word in self.words if re.fullmatch(r"(?!(?:19|20)\d\d$)[0-9]{4,40}", word)}  # and no year

    def word_for(self, token: str) -> str | None:
        """The word of the question of which this is a form, or which it begins with."""
        if token in FILLERS and token not in _NOUNS and token not in self.words:
            return None
        for stem in sorted(word_stems(token), key=len, reverse=True):
            if stem in self._word_of:
                return self._word_of[stem]
        return next((word for word in self.words if len(word) > 3 and token.startswith(word)), None)

    def forms_in(self, text: str) -> list[tuple[int, int, str]]:
        """Where a text has a word of the question in any form, and which word that is."""
        text = _plain(text)
        return sorted({*((*m.span(), word) for m in _TOKEN_RE.finditer(text) if m[0][0] in self._initials and (word := self.word_for(_MARKS_RE.sub("", m[0])))),
                       *((*m.span(), word) for word, same in self.numbers.items() for m in same.finditer(text))})

    def beginnings(self, word: str) -> set[str]:
        """The letters with which the forms of a word begin."""
        starts = set()
        for stem in word_stems(word):
            starts.add(stem[:-1] if len(stem) > 3 and stem[-1] in "ey" else stem)
            if stem[-1] in _CYRILLIC_CONSONANTS:
                starts.update(stem[:-1] + vowel + stem[-1] for vowel in "іїоеєь")
            if stem.endswith("іст"):
                starts.add(stem[:-3] + "ост")
            if stem[-1] in _BEFORE_I:
                starts.update(stem[:-1] + vowel + _BEFORE_I[stem[-1]] + "і" for vowel in ("", *"іїоеє"))
        if word in self._before:
            starts.update([f"{self._before[word]}\u02bc{start}" for start in starts])
        starts.update([start[:n] + "ё" + start[n + 1:] for start in starts for n, letter in enumerate(start) if letter == "е"])
        return {start for start in starts if not any(start != other and start.startswith(other) for other in starts)}

    def count(self, text: str) -> None:
        """Take note of the words of the question that a text has."""
        text = _plain(text)
        here = {self.word_for(_MARKS_RE.sub("", token)) for token in _TOKEN_RE.findall(text) if token[0] in self._initials}
        self.texts.update(word for word in self.words if word in here or word[0] >= _UNCUT and word in text or word in self.numbers and self.numbers[word].search(text))

    def weigh(self, word: str) -> float:
        """How much a word counts. One that stands in hundreds of texts, like the name of her creator, says little about each of them."""
        return (self.texts[word] or 25) ** -0.5  # one that stands nowhere may mean the same as another that does

    def answer(self, text: str) -> tuple[float, int]:
        """How much of the question a text covers, from 0 to 1, and the place where most of its words stand together."""
        text = _plain(text)
        # In Ukrainian a name stands in another case each time, and says no less in it. But in English `bills` are not Bill.
        # Nor is маркетинг Марк, which only begins with the same letters.
        found = [(m.start(), word, 1.0 if token == word else 0.97 if word[0] > "z" and word_stems(token) & word_stems(word) else 0.9) for m in _TOKEN_RE.finditer(text)
                 if m.group()[0] in self._initials and (word := self.word_for(token := _MARKS_RE.sub("", m.group())))]
        found.extend((m.start(), word, 1.0) for word, same in self.numbers.items() for m in same.finditer(text))
        for word in self.words:
            if word[0] >= _UNCUT:  # anywhere, also between other letters
                found.extend((m.start(), word, 1.0 if m[1] else 0.9) for m in re.finditer(rf"(?<![^\W_])({word})(?![^\W_])|{word}", text))
        found.sort()
        weights = {word: self.weigh(word) for word in self.words}

        def share(places: list[tuple[int, str, float]]) -> float:
            best: dict[str, float] = {}
            for _, word, like in places:
                best[word] = max(like * weights[word], best.get(word, 0.0))
            return sum(best.values()) / sum(weights.values())

        near, at = 0.0, 0
        for n, (first, _, _) in enumerate(found):
            here = share([place for place in found[n:n + 30] if place[0] < first + 80])
            if here >= near:  # the last of several, which is the newest in a diary
                near, at = here, first
        return (0.6 * share(found) + 0.4 * near, at) if found else (0.0, 0)


    def places(self, text: str, at: int, size: int, most: int) -> tuple[list[int], int]:
        """Of a long text the best place `at` and others that hold as much of the question, the later ones first, and how many more there are."""
        found = self.forms_in(text)
        held = lambda first: sum(self.weigh(word) for word in {word for start, _, word in found if first <= start < first + size})  # noqa: E731
        best, others = held(at), []
        for start, _, _ in reversed(found):
            if all(abs(start - other) >= size for other in (at, *others)) and held(start) >= 0.99 * best:
                others.append(start)
        return sorted([at, *others[:most - 1]]), max(0, len(others) - most + 1)


# The marks around the words of somebody else. An opening one without an attribute is only mentioned, as in her instructions.
_MARK_RE = re.compile(r"<(?:(/)|(?=untrusted_[a-z_]+\s))(untrusted_[a-z_]+)\b[^<>]*>")


def foreign_words(text: str, start: int, end: int) -> bool:
    """Whether a part of a text holds words that stand between such marks."""
    opened = None
    for tag in _MARK_RE.finditer(text):
        if not tag[1]:
            opened = opened or tag
        elif opened and opened[2] == tag[2]:
            if text[max(opened.end(), start):min(tag.start(), end)].strip():
                return True
            opened = None
    return bool(opened and text[max(opened.end(), start):end].strip())


def cut_out(text: str, start: int, end: int) -> str:
    """A part of a text. If it lies within the words of somebody else, it keeps the marks around them, and the `>` of a line that is quoted."""
    opened = before = None
    first, last = start, end
    for tag in _MARK_RE.finditer(text):
        if tag.end() > end:  # nobody can read half a mark
            last = min(end, tag.start())
            break
        if not tag[1]:
            opened = opened or tag
        elif opened and opened[2] == tag[2]:  # the end of another mark ends nothing: a stranger can have written it
            opened = None
        if tag.start() < start:
            before, first = opened, max(start, tag.end())
    bars = re.match("[> ]*", text[text.rfind("\n", 0, first) + 1:first])[0]
    part = f"{bars}{text[first:last]}".strip()
    if before:
        part = f"{before[0]}\n{part}"
    if opened:
        part += f"\n</{opened[2]}>"
    # What is quoted has its lines for itself, or the words that follow on one of them would count as quoted, too.
    lead, trail = "…\n" if part.startswith(">") else "… ", " …\n" if part.rpartition("\n")[2].startswith(">") else " …"
    return f"{lead if start else ''}{part}{trail if end < len(text) else ''}"


def excerpt(text: str, at: int, size: int) -> str:
    """The part of a long text around a place."""
    if len(text) <= size:
        return text
    start = max(0, min(at - size // 4, len(text) - size))
    while 0 < start < at and not text[start - 1].isspace() and text[start - 1] < _UNCUT:
        start += 1
    return cut_out(text, start, min(len(text), start + size))


WORDS_WEIGHT = 0.65  # the score of a text in which all words of a question stand
_LATER = " \u00b7 later: "  # between what a night has written of somebody as a whole and what later ones had to add. She reads it, too
_LETTER_COLUMNS = "m.id, m.sender_type, m.sender_id, m.recipient_type, m.recipient_id, m.content, m.attachments, m.created_at, b.name AS other"
# What she has written, or has read. A peer can have the name of a resident, so the types count as well.
_LETTER_OF_HERS = (
    "LEFT JOIN beings b ON b.id = CASE WHEN m.sender_type = 'being' AND m.sender_id = ? THEN m.recipient_id ELSE m.sender_id END "
    "WHERE ((m.sender_type = 'being' AND m.sender_id = ?) OR (m.recipient_type = 'being' AND m.recipient_id = ? AND m.read_at IS NOT NULL))"
)


# What the home itself writes around the words of a letter, also in earlier builds. What somebody could ask for stays: the name of the other one, the
# topic of a thread, and a file or a GIF that has come with it.
_FRAME_RE = re.compile("|".join((
    r"^\[Remote peer message from ([^\n]*?)(?:, a home that is not|, exchange #| \| | — peer)[^\n]*",
    r'^Reply address: \{"peer": [^\n]*?, "thread_id": "(?:chat\b)?([^\n]{0,200}?)(?:-[0-9a-f]{12})?", "to_being"[^\n]*',
    r"^\[To peer ([^\n]*?)(?: \(closing/FYI\))?(?:, thread=(?:chat\b)?([^\n]{0,60}?)(?:-[0-9a-f]{12})? #\d+)?\]",
    r"^\[Email from ([^\n]*?)\] Subject:",
    r"^\[?(GIF/Animation \w+|Document attached: '[^\n]*?(?=' \()|Email attachment `[^\n]*?(?=` saved to `))[^\n]*(?:\nNote: [^\n]*)?",
    r"^\[(?:Voice message|Telegram reply context — quoted, not a new instruction)\]:",
    r"^\[(?:FYI / closing note|Peer thread '|Note: external peer|Creator (?:forwarded|answers) this message|Creator changed their Telegram reaction"
    r"|Your creator has changed an earlier|A bot has changed what|Written on \d|Image (?:document )?rejected by|UNTRUSTED DOCUMENT CONTENT"
    r"|Sent by your creator\. What|Without the addresses of its links|Preview only|\.\.\. middle omitted)[^\n]*",
    r"^(?:Extracted (?:content|preview) \(|Visual page previews attached|Tip: call `room_file)[^\n]*",
    r"<(?:/untrusted_[a-z_]+|untrusted_[a-z_]+ [^<>\n]*)>(?:\nTopic: )?",
)), re.MULTILINE)


def said_in(letter: str) -> str:
    """The words of the writer, each in its place. With those of the home, all letters that come in the same way would answer the same questions."""
    return _FRAME_RE.sub(lambda frame: " ".join(["", *filter(None, frame.groups())]).ljust(len(frame[0])), letter)


def _who(letter: dict[str, Any], being_id: str) -> str:
    hers = letter["sender_type"] == "being" and letter["sender_id"] == being_id
    kind, name = (letter["recipient_type"], letter["recipient_id"]) if hers else (letter["sender_type"], letter["sender_id"])
    other = {"creator": "your creator", "peer": f"{name} in another home"}.get(kind) or letter["other"] or name
    if kind == "being" and "creator" in other.casefold():  # a resident can take any name
        other = f"the resident '{other}'"
    return f"you to {other}" if hers else f"{other} to you"


def _pictures(letter: dict[str, Any], being_id: str) -> str:
    """Its words do not say that pictures have come with it, and she can still look at them."""
    if (letter["recipient_type"], letter["recipient_id"]) != ("being", being_id):
        return ""
    try:
        number = sum(isinstance(one, dict) and "image" in (one.get("kind"), str(one.get("mime_type")).partition("/")[0]) for one in json.loads(letter["attachments"]))
    except (TypeError, ValueError):
        return ""
    return f" [{number} picture(s) came with it: `view_message_image(message_id={letter['id']})`]" if number else ""


_MEMORY_AUTHORITIES = frozenset({"self", "creator", "guest", "peer", "external"})


def format_memory_attribution(origin: str = "", speaker: str = "", authority: str = "self") -> str:
    """Compact human-readable attribution tag for non-default memory origin/speaker. Empty for plain self memories."""
    clean_origin = str(origin or "").strip()
    clean_speaker = str(speaker or "").strip()
    clean_auth = str(authority or "self").strip().lower()
    if not clean_origin and not clean_speaker and clean_auth in ("", "self"):
        return ""
    if clean_speaker:
        role = clean_auth if clean_auth and clean_auth != "self" else "speaker"
        base = f"{role} {clean_speaker}"
        return f"{base} via {clean_origin}" if clean_origin else base
    if clean_origin:
        return f"from {clean_origin}" if clean_auth in ("", "self") else f"{clean_auth} via {clean_origin}"
    return f"from {clean_auth}"


class MemoryEngine:
    def __init__(self, store: Store, embeddings: EmbeddingClient | None = None) -> None:
        self.store = store
        self.embeddings = embeddings
        # The embedding model for which catch_up() gives older memories a vector, the last one that it has tried, and when it goes on.
        self._vectors = ("", 0, 0.0)

    def add_memory(
        self,
        being_id: str,
        content: str,
        *,
        kind: str = "note",
        importance: int = 3,
        tags: list[str] | None = None,
        episode_id: int | None = None,
        supersedes_id: int | None = None,
        created_at: str = "",
        source: str = "",
        speaker: str = "",
        authority: str = "self",
    ) -> int:
        text = content.strip()
        if not text:
            raise ValueError("Memory content cannot be empty")
        imp = max(1, min(5, int(importance)))
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:10]
        clean_source = " ".join(str(source or "").split())[:80]
        clean_speaker = " ".join(str(speaker or "").split())[:80]
        clean_auth = str(authority or "self").strip().lower()
        if clean_auth not in _MEMORY_AUTHORITIES:
            clean_auth = "self"
        if clean_speaker and clean_auth == "self":
            clean_auth = "guest" if clean_source.startswith("social:") else "external"
        now = created_at or utc_now()
        sup_target = int(supersedes_id) if supersedes_id else None
        with self.store.tx() as c:
            if sup_target is not None:
                old_row = c.execute(
                    "SELECT id FROM memories WHERE id = ? AND being_id = ?",
                    (sup_target, being_id),
                ).fetchone()
                if old_row is None:
                    sup_target = None
                elif newer := c.execute(
                    "SELECT id FROM memories WHERE being_id = ? AND content = ? AND id > ? AND superseded_by IS NULL AND archived = 0 ORDER BY id DESC",
                    (being_id, text, sup_target),
                ).fetchone():  # she has saved these words since then, and a copy would be the next duplicate
                    c.execute("UPDATE memories SET superseded_by = ? WHERE id = ?", (newer["id"], sup_target))
                    return int(newer["id"])
            cur = c.execute(
                "INSERT INTO memories(being_id, kind, content, importance, tags, episode_id, created_at, last_accessed, source, speaker, authority) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (being_id, kind, text, imp, json.dumps(clean_tags, ensure_ascii=False), episode_id, now, now,
                 clean_source, clean_speaker, clean_auth),
            )
            mid = int(cur.lastrowid)
            if sup_target is not None and sup_target != mid:
                c.execute(
                    "UPDATE memories SET superseded_by = ? WHERE id = ? AND being_id = ?",
                    (mid, sup_target, being_id),
                )
        if self.embeddings and self.embeddings.enabled:
            self.store.after_commit(lambda: self.embeddings.index_memory(mid, text))  # it can take seconds
        return mid

    def recent_memories(self, being_id: str, limit: int = 8, *, include_superseded: bool = False) -> list[dict[str, Any]]:
        where_sup = "" if include_superseded else "AND superseded_by IS NULL "
        rows = self.store.query(
            f"SELECT id, kind, content, importance, tags, episode_id, created_at, last_accessed, access_count, superseded_by, source, speaker, authority "
            f"FROM memories WHERE being_id = ? AND archived = 0 {where_sup}ORDER BY id DESC LIMIT ?",
            (being_id, limit),
        )
        for r in rows:
            try:
                r["tags"] = json.loads(r["tags"])
            except Exception:
                r["tags"] = []
        return rows

    def note_links(self, being_id: str, title: str, content: str) -> dict[str, list[str]]:
        """Return existing outgoing [[wikilink]] targets and incoming backlinks for a note."""
        all_notes = self.store.query(
            "SELECT title, content FROM notes WHERE being_id = ?",
            (being_id,),
        )
        title_map = {one_key(n["title"]): str(n["title"]) for n in all_notes}
        self_low = one_key(title)
        outgoing: list[str] = []
        for target in extract_wikilinks(content):
            t_low = one_key(target)
            if t_low != self_low and t_low in title_map and title_map[t_low] not in outgoing:
                outgoing.append(title_map[t_low])
        backlinks: list[str] = []
        for n in all_notes:
            nt = str(n["title"])
            if one_key(nt) == self_low:
                continue
            refs = {one_key(r) for r in extract_wikilinks(str(n.get("content") or ""))}
            if self_low in refs and nt not in backlinks:
                backlinks.append(nt)
        return {"outgoing": outgoing, "backlinks": backlinks}

    def _resolve_latest_memory(self, being_id: str, start_id: int) -> dict[str, Any] | None:
        """Follow `superseded_by` chain safely (cycle-guarded) to the active correction."""
        visited: set[int] = set()
        cur_id = int(start_id)
        while cur_id not in visited:
            visited.add(cur_id)
            row = self.store.query_one(
                "SELECT id, kind, content, importance, tags, created_at, last_accessed, access_count, superseded_by, source, speaker, authority "
                "FROM memories WHERE id = ? AND being_id = ? AND archived = 0",
                (cur_id, being_id),
            )
            if row is None:
                return None
            nxt = row.get("superseded_by")
            if not nxt:
                return row
            cur_id = int(nxt)
        return None  # Older data can contain a cycle, where no record is current.

    def index_letters(self, count: int = 2000) -> bool:
        """Add letters from before there was an index for them, the newest first. False if none is left."""
        if not self.store.kv_get("letters_to_index"):
            return False
        with self.store.tx() as c:
            last = int(self.store.kv_get("letters_to_index"))  # another process may have been faster
            c.execute("INSERT INTO messages_fts(rowid, content) SELECT id, content FROM messages WHERE id > ? AND id <= ? ORDER BY id",
                      (last - count, last))
            self.store.kv_set("letters_to_index", max(0, last - count))
        return last > count

    def catch_up(self, *, seconds: float = 1.0) -> None:
        """One small step for letters from before there was an index, and for memories from before the embedding model was chosen."""
        self.index_letters()
        if not (self.embeddings and self.embeddings.enabled):
            return
        model, last, not_before = self._vectors
        if model != self.embeddings.model_spec:
            model, last, not_before = self.embeddings.model_spec, 2**63 - 1, 0.0
        until = time.monotonic() + seconds
        while not_before <= time.monotonic() < until:
            row = self.store.query_one(
                "SELECT m.id, m.content FROM memories m LEFT JOIN memory_signs s ON s.memory_id = m.id AND s.model = ? "
                "WHERE s.memory_id IS NULL AND m.id < ? ORDER BY m.id DESC LIMIT 1", (model, last),
            )
            if row is None:  # look again later, for those that failed and for new ones that the server has missed
                last, not_before = 2**63 - 1, time.monotonic() + 3600
            else:
                last = row["id"]
                if not self.embeddings.index_memory(last, row["content"]):  # the server is away, or it refuses this text
                    not_before = time.monotonic() + 600
        self._vectors = (model, last, not_before)

    def _candidates(
        self, index: str, question: Question, columns: str, source: str, params: tuple[Any, ...], *, text: str, most: int = 100, only: str = "",
    ) -> list[dict[str, Any]]:
        """Texts with all words of a question in any form, then those without its most frequent ones, and the best with any of them.

        The order of FTS5 alone would hide a long text behind many short ones that have one of the words. The question learns in
        how many of her texts each word stands. `source` needs a CROSS JOIN, or SQLite may ask the index about each single text. `only` is
        a condition that asks about the match itself.
        """
        rows: dict[int, dict[str, Any]] = {}
        matches = f"{index}_fts MATCH ?{only}"

        def search(condition: str, *values: str, order: str = "", limit: int = most) -> int:
            having = self.store.query(
                f"SELECT {columns} {source} AND {condition} ORDER BY {order}{index}_fts.rowid DESC LIMIT {limit}", (*params, *values),
            )
            for row in having:
                rows.setdefault(row["id"], row)
            return len(having)

        try:
            known = []
            for word in (word for word in question.words if word[0] < _UNCUT):
                starts = question.beginnings(word)
                terms = [row for start in starts for row in self.store.query(
                    f"SELECT term FROM {index}_words WHERE term >= ? AND term < ?", (start, start + "\U0010ffff"))]
                terms += self.store.query(  # behind an emoji, or in a Chinese sentence
                    f"SELECT term FROM {index}_words WHERE term >= ? AND ({' OR '.join('instr(term, ?)' for _ in starts)})", (_UNCUT, *starts))
                forms = {row["term"] for row in terms if any(question.word_for(part) == word for part in question_words(row["term"]))}
                match = " OR ".join(f'"{form}"' for form in sorted(forms, key=lambda form: (len(form), form))[:60])  # the word itself is among them
                texts = self.store.query_one(
                    f"SELECT COUNT(*) AS n FROM (SELECT 1 {source} AND {matches} LIMIT 2000)", (*params, match))["n"] if match else 0
                if texts:
                    question.texts[word] += texts
                    known.append((texts, f"({match})"))
            words = [match for _, match in sorted(known)]
            for n in range(len(words), 0, -1):
                if len(rows) < most:
                    search(matches, " AND ".join(words[:n]), order="rank, ")
            if words and len(rows) >= most:  # the shortest come first there, but what is new or important can be longer
                search(matches, " AND ".join(words), limit=50)
                if index == "memories":
                    search(matches, " AND ".join(words), order="m.importance DESC, ", limit=50)
            if len(words) > 1:
                search(matches, " OR ".join(words), order="rank, ", limit=min(most, 30))
            uncut = [word for word in question.words if word[0] >= _UNCUT]
            if len(uncut) > 1:  # the index does not know these words, so look through the texts themselves
                search(" AND ".join(f"instr({text}, ?)" for _ in uncut), *uncut)
            for word in uncut:  # it does so in Hebrew, Arabic or Korean, where the letters of a short word also stand in many others
                search(matches, f'"{word}"', order="rank, ")
                question.texts[word] += search(f"instr({text}, ?)", word)
            for word in sorted(question.numbers, key=len)[-5:]:  # it can stand there in groups
                question.texts[word] = max(question.texts[word], search(f"instr({_squeezed(text)}, ?)", word[-9:]))
        except sqlite3.Error as exc:  # a damaged index must not end a waking
            log.warning("Could not search the index of %s: %s", index, exc)
        return list(rows.values())

    def recall(
        self,
        being_id: str,
        query: str,
        *,
        limit: int = 8,
        now_utc: datetime | None = None,
        places: int = 1,
    ) -> list[dict[str, Any]]:
        """Hybrid search across memories, notes (with 1-hop [[wikilinks]]), positions, and living mental models. Of a long note up to so many `places`."""
        q = query.strip()
        if not q:
            return [
                {"source": "memory", "id": r["id"], "kind": r["kind"], "text": r["content"],
                 "importance": r["importance"], "created_at": r["created_at"], "score": 1.0,
                 "origin": r.get("source") or "", "speaker": r.get("speaker") or "", "authority": r.get("authority") or "self"}
                for r in self.recent_memories(being_id, limit=limit)
            ]

        question = Question(q)
        fts_hits: dict[int, float] = {}
        for row in self._candidates(
            "memories", question, "m.id, memories_fts.rank AS rank",
            "FROM memories_fts CROSS JOIN memories m ON m.id = memories_fts.rowid WHERE m.being_id = ? AND m.archived = 0", (being_id,),
            # The home gives each insight the tag `dream`. So in these only the words count, and those that match with the tags alone get a 0 here.
            text="m.content || m.tags", only=" AND (m.kind != 'dream' OR bm25(memories_fts, 1, 0) < 0)",
        ):
            # bm25 returns negative values (more negative = better)
            fts_hits[int(row["id"])] = 1.0 / (1.0 + max(0.0, 10.0 + float(row["rank"] or 0)))
        notes = {n["id"]: n for n in self._candidates(
            "notes", question, "n.id, n.title, n.content, n.updated_at",
            "FROM notes_fts CROSS JOIN notes n ON n.id = notes_fts.rowid WHERE n.being_id = ?", (being_id,),
            text="n.title || ' ' || n.content", most=40,
        )}
        positions = self.store.query(
            f"SELECT id, topic, stance, reasoning, confidence, counterargument, updated_at, {POSITION_HISTORY} FROM positions WHERE being_id = ?", (being_id,))
        models = self.store.query(
            "SELECT id, subject, summary, caveat, confidence, evidence_count, updated_at, replace(summary, ?, ' ') || ' ' || caveat AS words "
            "FROM mental_models WHERE being_id = ?", (_LATER, being_id))  # `See you later!` asks for none of them
        for row in positions:
            question.count(f"{row['topic']} {row['stance']} {row['reasoning']} {row['counterargument']} {row['held_before'] or ''} {row['changed_by'] or ''}")
        for row in models:
            question.count(f"{row['subject']} {row['words']}")
        # Nothing can be weighed before it is known everywhere how rare each word is.
        q_vec = _tokenize_hybrid(" ".join(question.words), question.weigh)

        q_dense = self.embeddings.embed(q) if (self.embeddings and self.embeddings.enabled) else None
        near = self.embeddings.nearest(being_id, q_dense) if q_dense else []

        # Pull candidate pool: recent 250 active memories + attributed memories + any FTS hits + those of a similar meaning
        pool = self.store.query(
            "SELECT id, kind, content, importance, tags, created_at, last_accessed, access_count, superseded_by, source, speaker, authority "
            "FROM memories WHERE being_id = ? AND archived = 0 ORDER BY id DESC LIMIT 250",
            (being_id,),
        )
        seen_ids = {int(r["id"]) for r in pool}
        for arow in self.store.query(
            "SELECT id, kind, content, importance, tags, created_at, last_accessed, access_count, superseded_by, source, speaker, authority "
            "FROM memories WHERE being_id = ? AND archived = 0 AND (speaker != '' OR source != '') ORDER BY id DESC LIMIT 250",
            (being_id,),
        ):
            aid = int(arow["id"])
            if aid not in seen_ids:
                pool.append(arow)
                seen_ids.add(aid)
        missing = [mid for mid in dict.fromkeys([*fts_hits, *near]) if mid not in seen_ids]
        if missing:
            placeholders = ",".join("?" for _ in missing)
            pool.extend(self.store.query(
                f"SELECT id, kind, content, importance, tags, created_at, last_accessed, access_count, superseded_by, source, speaker, authority "
                f"FROM memories WHERE being_id = ? AND archived = 0 AND id IN ({placeholders})",
                (being_id, *missing),
            ))

        vectors = self.embeddings.load_vectors([int(r["id"]) for r in pool]) if q_dense else {}
        query_norm = math.sqrt(sum(x * x for x in q_dense)) if q_dense else 0.0
        likeness = {mid: _cosine_with_norm(q_dense, query_norm, vector) for mid, vector in vectors.items()}
        # For such a model any two texts are somewhat alike, so only what goes beyond that says something about a memory.
        usual = sorted(likeness.values())[len(likeness) // 2] if len(likeness) > 20 else 0.0

        results: list[dict[str, Any]] = []
        mem_result_by_id: dict[int, dict[str, Any]] = {}
        superseded_hits: list[tuple[int, int, float]] = []  # (old_id, sup_target_id, base_score)

        for row in pool:
            mid = int(row["id"])
            attr_text = " ".join(x for x in (row.get("speaker") or "", row.get("source") or "") if x)
            base_words = row["content"] if row["kind"] == "dream" else f"{row['content']} {row['tags']}"
            words = f"{base_words} {attr_text}".strip() if attr_text else base_words
            sim = _cosine(q_vec, _tokenize_hybrid(words))
            fts_score = fts_hits.get(mid, 0.0)
            sem_score = max(0.0, (likeness[mid] - usual) / (1.01 - usual)) if mid in likeness else 0.0
            attr_hit = question.answer(attr_text)[0] if attr_text else 0.0
            has_match = sim > 0.05 or fts_score > 0.0 or sem_score > 0.25 or attr_hit > 0.0
            imp_boost = 0.04 * int(row["importance"]) if has_match else 0.0
            acc_count = int(row.get("access_count") or 0)
            acc_boost = min(0.06, 0.015 * math.log1p(acc_count)) if has_match else 0.0
            if sem_score > 0.0:
                base_score = sem_score * 0.50 + sim * 0.30 + fts_score * 0.20 + imp_boost + acc_boost
            else:
                base_score = sim * 0.72 + fts_score * 0.28 + imp_boost + acc_boost
            decay = _recency_reinforcement_factor(
                row.get("created_at"), row.get("last_accessed"), acc_count, int(row["importance"]), now_utc=now_utc
            )
            score = base_score * decay
            if fts_score or attr_hit:  # the words of the question count in a text of any length and age
                score = max(score, WORDS_WEIGHT * question.answer(words)[0] + imp_boost * decay)
            if score > 0.06:
                sup_by = row.get("superseded_by")
                attr_fields = {
                    "origin": row.get("source") or "",
                    "speaker": row.get("speaker") or "",
                    "authority": row.get("authority") or "self",
                }
                if sup_by:
                    superseded_hits.append((mid, int(sup_by), score))
                    entry = {
                        "source": "memory",
                        "id": mid,
                        "kind": row["kind"],
                        "text": f"[OUTDATED — superseded by #{int(sup_by)}] {row['content']}",
                        "importance": row["importance"],
                        "created_at": row["created_at"],
                        "superseded_by": int(sup_by),
                        "score": round(score * 0.35, 4),
                        **attr_fields,
                    }
                else:
                    entry = {
                        "source": "memory",
                        "id": mid,
                        "kind": row["kind"],
                        "text": row["content"],
                        "importance": row["importance"],
                        "created_at": row["created_at"],
                        "score": round(score, 4),
                        **attr_fields,
                    }
                results.append(entry)
                mem_result_by_id[mid] = entry

        # Follow contradiction chains: if an outdated memory matched, surface its latest active correction first!
        for old_id, sup_target_id, old_score in superseded_hits:
            latest = self._resolve_latest_memory(being_id, sup_target_id)
            if not latest:
                continue
            lid = int(latest["id"])
            if old_id in mem_result_by_id and lid != sup_target_id:
                mem_result_by_id[old_id]["superseded_by"] = lid
                mem_result_by_id[old_id]["text"] = mem_result_by_id[old_id]["text"].replace(
                    f"#{sup_target_id}]", f"#{lid}]", 1
                )
            boosted = round(min(1.5, max(old_score * 1.05, 0.12)), 4)
            if lid in mem_result_by_id:
                if boosted > mem_result_by_id[lid]["score"]:
                    mem_result_by_id[lid]["score"] = boosted
            else:
                corr_entry = {
                    "source": "memory",
                    "id": lid,
                    "kind": latest["kind"],
                    "text": f"{latest['content']} (updates outdated memory #{old_id})",
                    "importance": latest["importance"],
                    "created_at": latest["created_at"],
                    "score": boosted,
                    "origin": latest.get("source") or "",
                    "speaker": latest.get("speaker") or "",
                    "authority": latest.get("authority") or "self",
                }
                results.append(corr_entry)
                mem_result_by_id[lid] = corr_entry

        # Also check notes + 1-hop [[wikilink]] graph expansion
        latest = self.store.query(
            "SELECT id, title, content, updated_at FROM notes WHERE being_id = ? ORDER BY updated_at DESC LIMIT 80",
            (being_id,),
        )
        note_result_ids: set[int] = set()
        diaries: dict[int, tuple[str, int]] = {}
        strong_note_hits: list[tuple[dict[str, Any], float]] = []
        for nrow in {**notes, **{n["id"]: n for n in latest}}.values():
            sim = _cosine(q_vec, _tokenize_hybrid(f"{nrow['title']} {nrow['content'][:2000]}"))
            by_words, at = self._by_words(question, nrow["title"], nrow["content"]) if nrow["id"] in notes else (0.0, 0)
            nscore = max(sim * 0.85, by_words)
            if nscore > 0.07:
                results.append({
                    "source": "note",
                    "id": int(nrow["id"]),
                    "title": nrow["title"],
                    "text": f"[{nrow['title']}] {excerpt(nrow['content'], at, 400)}",
                    "created_at": nrow["updated_at"],
                    "score": round(nscore, 4),
                })
                note_result_ids.add(int(nrow["id"]))
                if by_words and len(nrow["content"]) > 400:
                    diaries[int(nrow["id"])] = nrow["content"], at
                if nscore > 0.12:
                    strong_note_hits.append((nrow, nscore))

        strong_note_hits.sort(key=lambda hit: (-hit[1], int(hit[0]["id"])))
        ids_by_title = {one_key(n["title"]): n["id"] for n in self.store.query(
            "SELECT id, title FROM notes WHERE being_id = ?", (being_id,))} if strong_note_hits else {}
        for parent_note, parent_score in strong_note_hits[:3]:
            for target in extract_wikilinks(str(parent_note.get("content") or ""))[:4]:
                linked_id = ids_by_title.get(one_key(target))
                if linked_id is None or linked_id in note_result_ids:
                    continue
                linked = self.store.query_one("SELECT id, title, content, updated_at FROM notes WHERE id = ?", (linked_id,))
                snippet = excerpt(linked["content"], 0, 360)
                results.append({
                    "source": "note",
                    "id": int(linked["id"]),
                    "title": linked["title"],
                    "text": f"[{linked['title']}] (linked from [[{parent_note['title']}]]) {snippet}",
                    "created_at": linked["updated_at"],
                    "score": round(parent_score * 0.78, 4),
                })
                note_result_ids.add(int(linked["id"]))

        # Also check positions
        for prow in positions:
            body = f"{prow['stance']} — {prow['reasoning']}"
            if prow["counterargument"]:
                body += f" | Strongest counterargument: {prow['counterargument']}"
            if prow["held_before"]:
                body += f" | Before that I held: {prow['held_before']}"
            if prow["changed_by"]:
                body += f" | What has changed it: {prow['changed_by']}"
            sim = _cosine(q_vec, _tokenize_hybrid(f"{prow['topic']} {body}"))
            pscore = max(sim * 0.9, self._by_words(question, prow["topic"], body)[0])
            if pscore > 0.07:
                results.append({
                    "source": "position",
                    "id": int(prow["id"]),
                    "topic": prow["topic"],
                    "text": f"Position on '{prow['topic']}' (confidence {prow['confidence']:.2f}): {body}",
                    "created_at": prow["updated_at"],
                    "score": round(pscore, 4),
                })

        # Also check Living Mental Models (full untruncated summary + caveat)
        for mrow in models:
            caveat_txt = (mrow.get("caveat") or "").strip()
            sim = _cosine(q_vec, _tokenize_hybrid(f"{mrow['subject']} {mrow['words']}"))
            mscore = max(sim * 0.92, self._by_words(question, mrow["subject"], mrow["words"])[0])
            if mscore > 0.07:
                full_txt = (
                    f"Mental model '{mrow['subject']}' (confidence {float(mrow['confidence']):.0%}, "
                    f"refined {mrow['evidence_count']}x): {mrow['summary']}"
                )
                if caveat_txt:
                    full_txt += f" | Open check / caveat: {caveat_txt}"
                results.append({
                    "source": "mental_model",
                    "id": int(mrow["id"]),
                    "subject": mrow["subject"],
                    "text": full_txt,
                    "created_at": mrow["updated_at"],
                    "score": round(mscore, 4),
                })

        results.sort(key=lambda item: (-item["score"], _SOURCE_RANK.get(str(item.get("source") or ""), 9), int(item.get("id") or 0)))
        top = results[:limit]
        for hit in top if places > 1 else ():  # she asked for the surgery, and got only the line about its last bill
            if hit["source"] == "note" and hit["id"] in diaries:
                text, at = diaries[hit["id"]]
                shown, more = question.places(text, at, 250, places)
                if len(shown) > 1:
                    hit["text"] = f"[{hit['title']}] " + "\n…\n".join(excerpt(text, place, 250).strip() for place in shown) + (
                        f"\n({more} more places. `read_note` shows the whole note, and `inspect_output` searches in it.)" if more else "")

        # Touch access counters for returned memories
        mem_ids = [r["id"] for r in top if r["source"] == "memory"]
        if mem_ids:
            now = utc_now()
            with self.store.tx() as c:
                for mid in mem_ids:
                    c.execute(
                        "UPDATE memories SET last_accessed = ?, access_count = access_count + 1 WHERE id = ?",
                        (now, mid),
                    )
        return top

    @staticmethod
    def _by_words(question: Question, title: str, text: str) -> tuple[float, int]:
        """A score for a text of any length that has the words of a question, a better one if its title has them. And where they stand."""
        whole, at = question.answer(f"{title} {text}")
        bonus = 0.12 * min(1.0, 1000 / max(1, len(text)))  # that of a memory of importance 3. A long diary has words for every question
        return whole and WORDS_WEIGHT * whole + 0.2 * question.answer(title)[0] + bonus, max(0, at - len(title) - 1)

    def letters(self, being_id: str, query: str, *, limit: int = 3) -> list[dict[str, Any]]:
        """The letters that answer a question best, among all that she has written or read, whoever the other one is."""
        while self.index_letters():
            pass
        for most in (100, 5000):
            question, evenly = Question(query), Question(query)  # for the second one all words count the same
            hits, unsaid = [], 0
            found = self._candidates(
                "messages", question, _LETTER_COLUMNS,
                f"FROM messages_fts CROSS JOIN messages m ON m.id = messages_fts.rowid {_LETTER_OF_HERS}", (being_id,) * 3, text="m.content", most=most,
            )
            for m in found:
                said = said_in(m["content"])
                worth, at = question.answer(said)
                unsaid += not worth
                ends = re.search(r"[.!?\n]", m["content"][at:])
                asks = bool(ends) and ends[0] == "?"
                if worth >= 0.3 or evenly.answer(said)[0] >= 0.3:
                    hits.append((round(worth, 1), not asks, m["id"], m, at, worth))
            if not unsaid or len(found) < most:
                break  # otherwise those that have the words only around them can have hidden a longer letter
        different: dict[str, tuple[float, dict[str, Any], int]] = {}
        # Among equals an answer helps more than a letter that asks the same, and the newest most.
        for worth, _, _, m, at, _ in sorted(hits, key=lambda hit: hit[:3], reverse=True):
            different.setdefault(m["content"], (worth, m, at))
        shown = list(different.values())[:limit]
        if hits:  # Ян is not Яна: however often newer ones name her, that with the very word stays among them
            worth, _, _, m, at, _ = max(hits, key=lambda hit: (*hit[:2], hit[5], hit[2]))
            if m["content"] not in list(different)[:limit]:
                shown[-1] = (worth, m, at)
        return [{
            "source": "message", "id": m["id"], "created_at": m["created_at"], "score": round(WORDS_WEIGHT * worth, 4),
            "text": f"{_who(m, being_id)}:{_pictures(m, being_id)} {excerpt(m['content'], at, 1200)}"
                    + (f" (`recall(query='message #{m['id']}')` shows all of it)" if len(m["content"]) > 1200 else ""),
        } for worth, m, at in shown]

    def letter(self, being_id: str, message_id: int) -> dict[str, Any] | None:
        """One of her own letters by its number."""
        m = self.store.query_one(f"SELECT {_LETTER_COLUMNS} FROM messages m {_LETTER_OF_HERS} AND m.id = ?", (being_id, being_id, being_id, message_id))
        return m and dict(m, who=_who(m, being_id), pictures=_pictures(m, being_id))

    def associate(self, being_id: str, cues: list[str], *, limit: int = 3) -> list[dict[str, Any]]:
        """Silently surface a few active associative memories triggered by incoming messages or intentions."""
        joined = " ".join(said_in("\n".join(c for c in cues if c)).split())
        if len(joined) < 4:
            return []
        hits = self.recall(being_id, joined, limit=limit + 4)
        return [h for h in hits if h["score"] >= 0.14 and not h.get("superseded_by")][:limit]
