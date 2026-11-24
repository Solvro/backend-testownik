from dataclasses import dataclass, field
from uuid import uuid4

from django.conf import settings
from openai import ContentFilterFinishReasonError, LengthFinishReasonError, OpenAI
from rest_framework.exceptions import ValidationError

from quizzes.models import QuestionType
from quizzes.services.question_validation import validate_question

from .errors import QuizGenerationUnavailable
from .prompts import PROMPT_QUIZ_GENERATOR
from .quiz_schema import Quiz

OPENAI_TIMEOUT_SECONDS = 120
MIN_ANSWERS = 2
MAX_ANSWERS = 5


@dataclass
class ChunkResult:
    index: int
    quiz: Quiz | None = None
    usage: dict = field(default_factory=dict)
    finish_reason: str = ""
    error: str = ""


def get_openai_client() -> OpenAI:
    api_key = getattr(settings, "OPENAI_API_KEY", None)
    if not api_key:
        raise QuizGenerationUnavailable("not_configured", "Quiz generation is not configured.")
    return OpenAI(api_key=api_key, timeout=OPENAI_TIMEOUT_SECONDS)


def _usage(completion) -> dict:
    usage = getattr(completion, "usage", None)
    if usage is None:
        return {}
    details = getattr(usage, "prompt_tokens_details", None)
    cached = (getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
    prompt_tokens = usage.prompt_tokens or 0
    return {
        # Cached prompt tokens are billed at the cache read weight, not the input weight.
        "input_tokens": max(0, prompt_tokens - cached),
        "cache_read_tokens": cached,
        "output_tokens": usage.completion_tokens or 0,
    }


def generate_quiz(
    *, client: OpenAI, model: str, index: int, chunk: str, question_count: int, difficulty: str
) -> ChunkResult:
    """Run one provider call. Never raises, so the caller can account for every call."""
    prompt = f"""
Generate quiz strictly from this content:
question_count: {question_count}
difficulty: {difficulty}

content:
{chunk}
"""
    try:
        completion = client.chat.completions.parse(
            model=model,
            messages=[{"role": "system", "content": PROMPT_QUIZ_GENERATOR}, {"role": "user", "content": prompt}],
            response_format=Quiz,
        )
    except (LengthFinishReasonError, ContentFilterFinishReasonError) as error:
        completion = getattr(error, "completion", None)
        return ChunkResult(
            index=index,
            usage=_usage(completion),
            finish_reason="length" if isinstance(error, LengthFinishReasonError) else "content_filter",
            error=type(error).__name__,
        )
    except Exception as error:  # Provider and network errors must not escape the worker pool.
        return ChunkResult(index=index, error=type(error).__name__)

    choice = completion.choices[0]
    message = choice.message
    return ChunkResult(
        index=index,
        quiz=message.parsed,
        usage=_usage(completion),
        finish_reason=choice.finish_reason or "",
        error="refusal" if message.parsed is None else "",
    )


def _build_question(question, order: int) -> dict | None:
    answers = [
        {"id": str(uuid4()), "order": position, "text": answer.text.strip(), "is_correct": answer.is_correct}
        for position, answer in enumerate(question.answers, start=1)
        if answer.text.strip()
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


def build_quiz(quizzes: list[Quiz]) -> dict:
    """Merge per-chunk results into the current quiz format, dropping invalid questions."""
    questions = []
    for quiz in quizzes:
        for question in quiz.questions:
            built = _build_question(question, len(questions) + 1)
            if built is not None:
                questions.append(built)
    first = quizzes[0] if quizzes else None
    return {
        "title": (first.title.strip() if first else "") or "Wygenerowany quiz",
        "description": first.description.strip() if first else "",
        "is_ai_generated": True,
        "questions": questions,
    }
