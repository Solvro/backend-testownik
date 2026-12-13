"""Shared server grading; keep the JSON vectors in sync with the client."""

import re
import unicodedata

from quizzes.models import OpenMatching, QuestionType

DIGITS = frozenset("0123456789")
SUPERSCRIPTS = re.compile("[²³¹⁰-⁾]+")
DASHES = re.compile("[‐-―−]")
TIMES = re.compile("[·×∙⋅]")
DIVIDES = re.compile("[÷⁄∕]")
# The stroke of ≠ is a combining mark too, but it changes the meaning.
STROKE = "̸"
OPERATORS = frozenset("*/#%‰" + STROKE)
# Beyond this many code points the similar comparison only checks equality.
LONG_ANSWER = 512


class GradingError(ValueError):
    pass


def normalize(text: str) -> str:
    return re.sub(r"[\s﻿]+", " ", unicodedata.normalize("NFC", text)).strip().lower()


def split_answer(text: str) -> tuple[list[str], list[str]]:
    """Splits an answer into words, where typos are forgiven, and marks, which must be the same.

    Marks are numbers, signs and operators; there is always one more word than
    marks. Words lose their diacritics and punctuation. A comma and a dot both
    separate decimals; numbers with several of them, such as a date or a list,
    are taken apart. Spaces between thousands are dropped. A minus is a sign
    only in front of a number, a lone letter, a bracket, a root or infinity.
    """
    # An exponent is a number of its own: 10² is not 102.
    text = SUPERSCRIPTS.sub(lambda match: "^" + match.group(), normalize(text).replace("ł", "l"))
    text = unicodedata.normalize("NFKD", text)
    text = DIVIDES.sub("/", TIMES.sub("*", DASHES.sub("-", text)))
    chars = [c for c in text if c == STROKE or not unicodedata.category(c).startswith("M")]

    def at(index):
        return chars[index] if 0 <= index < len(chars) else ""

    def digits_from(index):
        while at(index) in DIGITS:
            index += 1
        return index

    words, marks, word = [], [], ""
    i = 0
    while i < len(chars):
        char = chars[i]
        if char in DIGITS:
            end = digits_from(i)
            digits = "".join(chars[i:end])
            if len(digits) <= 3:
                while at(end) == " " and digits_from(end + 1) == end + 4:
                    digits += "".join(chars[end + 1 : end + 4])
                    end += 4
            parts = [digits]
            while at(end) in {".", ","} and digits_from(end + 1) > end + 1:
                following = digits_from(end + 1)
                parts.append("".join(chars[end + 1 : following]))
                end = following
            for part in [".".join(parts)] if len(parts) == 2 else parts:
                words.append(word)
                word = ""
                marks.append(part)
            i = end
            continue
        if char == "-":
            following, previous = at(i + 1), at(i - 1)
            signs = (
                following in DIGITS or following in {"(", "√", "∞"} or (following.isalpha() and not at(i + 2).isalpha())
            )
            is_mark = signs and not previous.isalnum() and previous != ")"
        else:
            is_mark = char in OPERATORS or unicodedata.category(char) == "Sm"
        if is_mark:
            words.append(word)
            word = ""
            marks.append(char)
        elif char == " " or char.isalnum():
            word += char
        i += 1
    words.append(word)
    return [re.sub(r"\s+", " ", w).strip() for w in words], marks


def allowance(n: int) -> int:
    if n < 4:
        return 0
    if n <= 7:
        return 1
    if n <= 15:
        return 2
    return 3


def osa_distance(first: str, second: str) -> int:
    previous_previous = None
    previous = list(range(len(second) + 1))
    for i, a in enumerate(first, 1):
        current = [i]
        for j, b in enumerate(second, 1):
            distance = min(current[j - 1] + 1, previous[j] + 1, previous[j - 1] + (a != b))
            if i > 1 and j > 1 and a == second[j - 2] and first[i - 2] == b:
                distance = min(distance, previous_previous[j - 2] + 1)
            current.append(distance)
        previous_previous, previous = previous, current
    return previous[-1]


def matches_similar(typed, expected) -> bool:
    """Whether the split `typed` is the split `expected`, give or take a few typos in its words."""
    typed_words, typed_marks = typed
    words, marks = expected
    if typed_marks != marks:
        return False
    typed_length, length = sum(map(len, typed_words)), sum(map(len, words))
    if length == 0 and not marks:
        # Nothing to compare, as for an answer of punctuation alone.
        return False
    if typed_length > LONG_ANSWER or length > LONG_ANSWER:
        return typed_words == words
    left = allowance(length)
    if abs(typed_length - length) > left:
        return False
    for typed_word, word in zip(typed_words, words, strict=True):
        left -= osa_distance(typed_word, word)
        if left < 0:
            return False
    return True


def matches_open(typed: str, accepted: list[str], mode: str) -> bool:
    if mode not in OpenMatching.values:
        raise GradingError("Nieobsługiwany sposób dopasowania odpowiedzi.")
    normalized = normalize(typed)
    if any(normalize(answer) == normalized for answer in accepted):
        return True
    if mode == OpenMatching.EXACT:
        return False
    split = split_answer(typed)
    return any(matches_similar(split, split_answer(answer)) for answer in accepted)


def grade(question, selected) -> bool:
    if not isinstance(selected, list):
        raise GradingError("Odpowiedzi muszą być listą.")
    answers = list(question.answers.all())
    if question.type == QuestionType.OPEN:
        if selected == []:
            return False
        if len(selected) != 1 or not isinstance(selected[0], str):
            raise GradingError("Pytanie otwarte wymaga jednej odpowiedzi tekstowej.")
        return matches_open(selected[0], [a.text for a in answers if a.is_correct], question.open_matching)
    if question.type not in {QuestionType.SINGLE_CHOICE, QuestionType.MULTIPLE_CHOICE, QuestionType.TRUE_FALSE}:
        raise GradingError("Nieobsługiwany typ pytania.")
    selected_ids = {str(answer) for answer in selected}
    if not selected_ids.issubset({str(answer.id) for answer in answers}):
        raise GradingError("Co najmniej jedna odpowiedź nie należy do tego pytania.")
    return selected_ids == {str(answer.id) for answer in answers if answer.is_correct}
