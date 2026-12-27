"""Comparing plans. A resident has one at a time, a text with one hour, and many models write it anew in each waking: in another order, in other words,
with something new in the middle of it, or without what they have done meanwhile."""

from __future__ import annotations

import re
from collections import Counter

_HOUR = r"\(20\d\d-\d\d-\d\d \d\d:\d\d[^()]*\)"  # as with_hour() writes it
_PARTS_RE = re.compile(rf"\S.*?(?:[.!?;](?=\s|\Z)(?:\s*{_HOUR})?|\n|\Z)", re.DOTALL)


def with_hour(part: str, hour: str) -> str:
    """A part of a plan with its hour behind it, if the home has not written one there already."""
    return part if re.search(rf"{_HOUR}\s*\Z", part) else f"{part} ({hour})"


def _flat(text: str) -> str:
    return " ".join(re.sub(_HOUR, "", text).casefold().split()).strip(" .!?;")


def left_out(plan: str, said: str) -> str:
    """The parts of a plan that another text does not hold word for word. `The meeting` is not kept in `the meeting with Olena`, and what the home has
    written down for two hours must stand there twice."""
    there, times, missing = _flat(said), Counter(), []
    for part in _PARTS_RE.findall(plan):
        words = _flat(part)
        times[words] += bool(re.search(_HOUR, part))
        if words and len(re.findall(rf"(?<!\w){re.escape(words)}(?=\s*(?:[^\w\s]|\Z))", there)) < max(1, times[words]):
            missing.append(part.strip())
    return " ".join(missing)


def own_words(text: str, other: str) -> set[str]:
    """What a text is about and the other one is not, in whatever form the words stand there."""
    from ..memory.recall import Question  # the memory uses charter.py, which uses this module

    text, other = (re.sub(_HOUR, "", one) for one in (text, other))
    question, numbers = Question(text), (set(re.findall(r"\d+", one)) for one in (text, other))
    return {word for *_, word in question.forms_in(text)} - {word for *_, word in question.forms_in(other)} - {"creator"} | next(numbers) - next(numbers)


def restates(plan: str, said: str) -> bool:
    """Whether a text says the plan again, maybe in other words or in another order, and nothing else."""
    return not left_out(plan, said) and not left_out(said, plan) or len(re.findall(_HOUR, plan)) < 2 and not own_words(plan, said) and not own_words(said, plan)
