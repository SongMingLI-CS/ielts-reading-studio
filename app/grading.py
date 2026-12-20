"""Shared answer policy for the web scorer and self-contained HTML exports."""

import re
import unicodedata

from app.models import Question, QuestionGroup, QuestionType

OPTION_PREFIX = re.compile(r"^\s*([A-Za-z]{1,4}|\d{1,2})\s*[.)、]\s*")


def _multiple_choice_count(instructions: str) -> int:
    match = re.search(r"(?i)choose\s+(two|three|2|3)\b", instructions)
    return {"two": 2, "three": 3, "2": 2, "3": 3}.get(match.group(1).lower(), 1) if match else 1


def _normalize(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value))
    return " ".join(text.strip().split()).casefold()


def _leading_token(option: str) -> str | None:
    match = OPTION_PREFIX.match(option)
    return match.group(1).strip() if match else None


def _option_variants(options: list[str], answer: str) -> list[str]:
    """Accept either the option text or its leading label ("viii", "B", ...).

    Matching Headings answers are stored as the heading label while Multiple
    Choice answers are stored as the full option text, so both spellings must
    grade as correct whichever one the answering widget submits.
    """
    accepted = [answer]
    normalized_answer = _normalize(answer)
    for option in options:
        token = _leading_token(option)
        if normalized_answer == _normalize(option) or (
            token is not None and normalized_answer == _normalize(token)
        ):
            accepted.append(option)
            if token:
                accepted.append(token)
    return [value for value in dict.fromkeys(accepted) if value]


def marking_key(group: QuestionGroup, question: Question) -> dict:
    """Canonical choices use the printed labels, including for full-text widgets."""
    multiple = group.type == QuestionType.MULTIPLE_CHOICE
    count = _multiple_choice_count(group.instructions) if multiple else 1
    aliases = {}
    for option in group.options:
        label = _normalize(_leading_token(option) or option)
        aliases[_normalize(option)] = label
        aliases[label] = label
    sets = []
    for value in (question.answer, *question.acceptable_answers):
        # Single choices may contain commas. Only split explicit multi-answer keys.
        parts = value.replace(";", ",").split(",") if count > 1 else [value]
        parts = [_normalize(part) for part in parts]
        resolved = [aliases.get(part, part) for part in parts]
        if len(resolved) == len(set(resolved)) == count and all(resolved):
            sets.append(resolved)
    return {"aliases": aliases, "sets": sets, "count": count, "multiple": multiple}


def mark(submitted: str | list[str], key: dict) -> bool:
    if isinstance(submitted, list) and not key["multiple"]:
        return False
    values = submitted if isinstance(submitted, list) else [submitted]
    normalized = [_normalize(value) for value in values]
    chosen = {key["aliases"].get(value, value) for value in normalized}
    return (
        len(chosen) == len(values) == key["count"]
        and "" not in chosen
        and any(chosen == set(target) for target in key["sets"])
    )


def _matches(submitted: str | list[str], accepted: list[str], question_type: QuestionType) -> bool:
    """Compatibility entry for callers without a QuestionGroup."""
    if isinstance(submitted, list):
        if question_type != QuestionType.MULTIPLE_CHOICE or not submitted:
            return False
        chosen = {_normalize(value) for value in submitted}
        return "" not in chosen and len(chosen) == len(submitted) and any(
            chosen == {_normalize(part) for part in answer.replace(";", ",").split(",") if part.strip()}
            for answer in accepted
        )
    normalized = _normalize(submitted)
    return bool(normalized) and normalized in {_normalize(answer) for answer in accepted}
