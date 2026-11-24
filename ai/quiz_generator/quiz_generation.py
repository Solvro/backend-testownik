from dataclasses import dataclass, field
from uuid import uuid4

from django.conf import settings
from openai import OpenAI
from pydantic import ValidationError as PydanticValidationError
from rest_framework.exceptions import ValidationError

from quizzes.models import QuestionType
from quizzes.models import Quiz as QuizModel
from quizzes.services.question_validation import validate_question

from .errors import QuizGenerationUnavailable
from .prompts import PROMPT_QUIZ_GENERATOR
from .quiz_schema import RESPONSE_FORMAT, Quiz

# One retry absorbs a transient upstream error without stacking timeouts inside a web request.
OPENAI_TIMEOUT_SECONDS = 90
OPENAI_MAX_RETRIES = 1
MIN_ANSWERS = 2
MAX_ANSWERS = 5
TITLE_MAX_LENGTH = QuizModel._meta.get_field("title").max_length


@dataclass
class ChunkResult:
    index: int
    quiz: Quiz | None = None
    usage: dict = field(default_factory=dict)
    finish_reason: str = ""
    error: str = ""


def require_api_key() -> str:
    api_key = getattr(settings, "OPENAI_API_KEY", None)
    if not api_key:
        raise QuizGenerationUnavailable("not_configured", "Quiz generation is not configured.")
    return api_key


def get_openai_client() -> OpenAI:
    return OpenAI(api_key=require_api_key(), timeout=OPENAI_TIMEOUT_SECONDS, max_retries=OPENAI_MAX_RETRIES)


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
    *,
    client: OpenAI,
    model: str,
    index: int,
    chunk: str,
    question_count: int,
    difficulty: str,
    max_output_tokens: int,
) -> ChunkResult:
    """Run one provider call. Never raises, so the caller can account for every call.

    Usage is read from the completion before its content is validated, so a
    billed response with unusable content is still recorded.
    """
    prompt = f"""Generate quiz strictly from the document below.
question_count: {question_count}
difficulty: {difficulty}

<document>
{chunk}
</document>
"""
    try:
        completion = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": PROMPT_QUIZ_GENERATOR}, {"role": "user", "content": prompt}],
            response_format=RESPONSE_FORMAT,
            max_completion_tokens=max_output_tokens,
        )
    except Exception as error:  # Provider and network errors must not escape the worker pool.
        return ChunkResult(index=index, error=type(error).__name__)

    result = ChunkResult(index=index, usage=_usage(completion))
    try:
        choice = completion.choices[0]
        result.finish_reason = choice.finish_reason or ""
        if choice.message.refusal:
            result.error = "refusal"
        elif choice.finish_reason == "length":
            result.error = "length"
        else:
            result.quiz = Quiz.model_validate_json(choice.message.content or "")
    except (IndexError, AttributeError, TypeError):
        result.error = "empty_response"
    except PydanticValidationError:
        result.error = "invalid_output"
    return result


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
