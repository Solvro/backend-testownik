import re
from dataclasses import dataclass, field
from uuid import uuid4

from rest_framework.exceptions import ValidationError

from quizzes.models import QuestionType
from quizzes.models import Quiz as QuizModel
from quizzes.services.question_validation import validate_question

from .quiz_schema import Quiz

MIN_ANSWERS = 2
MAX_ANSWERS = 5
CLOSING_FENCE = re.compile(r"</(document)", re.IGNORECASE)
TITLE_MAX_LENGTH = QuizModel._meta.get_field("title").max_length


@dataclass
class ChunkResult:
    index: int
    quiz: Quiz | None = None
    usage: dict = field(default_factory=dict)
    finish_reason: str = ""
    error: str = ""


def token_count(value) -> int:
    """A provider-reported token count, or 0 when it is missing or malformed."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def build_prompt(chunk: str, question_count: int, difficulty: str) -> str:
    # A literal closing tag in the PDF must not end the document fence early.
    document = CLOSING_FENCE.sub(r"<\\/\1", chunk)
    return f"""Generate quiz strictly from the document below.
question_count: {question_count}
difficulty: {difficulty}

<document>
{document}
</document>
"""


def _build_question(question, order: int) -> dict | None:
    # Drop blank answers before numbering them, so order stays 1..n.
    non_blank = [(answer.text.strip(), answer.is_correct) for answer in question.answers if answer.text.strip()]
    answers = [
        {"id": str(uuid4()), "order": position, "text": text, "is_correct": is_correct}
        for position, (text, is_correct) in enumerate(non_blank, start=1)
    ]
    if not question.text.strip() or not MIN_ANSWERS <= len(answers) <= MAX_ANSWERS:
        return None
    data = {
        "id": str(uuid4()),
        "order": order,
        "text": question.text.strip(),
        "explanation": question.explanation.strip(),
        "type": QuestionType.MULTIPLE_CHOICE if question.multiple else QuestionType.SINGLE_CHOICE,
        "is_ai_generated": True,
        "answers": answers,
    }
    try:
        validate_question(data)
    except ValidationError:
        return None
    if data["type"] == QuestionType.MULTIPLE_CHOICE and not any(answer["is_correct"] for answer in answers):
        return None
    return data


def build_quiz(quizzes: list[Quiz], question_count: int) -> dict:
    """Merge per-chunk results into the current quiz format, dropping invalid questions."""
    questions = []
    for quiz in quizzes:
        for question in quiz.questions:
            if len(questions) >= question_count:
                break
            built = _build_question(question, len(questions) + 1)
            if built is not None:
                questions.append(built)
    title = next((title for quiz in quizzes if (title := quiz.title.strip())), "Wygenerowany quiz")
    description = next((description for quiz in quizzes if (description := quiz.description.strip())), "")
    return {
        "title": title[:TITLE_MAX_LENGTH],
        "description": description,
        "is_ai_generated": True,
        "questions": questions,
    }
