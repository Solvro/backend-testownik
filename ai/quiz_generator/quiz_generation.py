import re
from dataclasses import dataclass, field
from uuid import uuid4

from django.conf import settings
from openai import APITimeoutError, OpenAI
from pydantic import ValidationError as PydanticValidationError
from rest_framework.exceptions import ValidationError

from quizzes.models import QuestionType
from quizzes.models import Quiz as QuizModel
from quizzes.services.question_validation import validate_question

from .errors import QuizGenerationUnavailable
from .prompts import PROMPT_QUIZ_GENERATOR
from .quiz_schema import RESPONSE_FORMAT, Quiz

# No SDK retries: a retried timeout doubles both the wait and the bill. A failed call only
# drops its chunk's questions, since the other calls of the request still return theirs.
OPENAI_TIMEOUT_SECONDS = 120
OPENAI_MAX_RETRIES = 0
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


def require_api_key() -> str:
    api_key = getattr(settings, "OPENAI_API_KEY", None)
    if not api_key:
        raise QuizGenerationUnavailable("not_configured", "Quiz generation is not configured.")
    return api_key


def get_openai_client() -> OpenAI:
    return OpenAI(api_key=require_api_key(), timeout=OPENAI_TIMEOUT_SECONDS, max_retries=OPENAI_MAX_RETRIES)


def _token_count(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _usage(completion) -> dict:
    usage = getattr(completion, "usage", None)
    if usage is None:
        return {}
    details = getattr(usage, "prompt_tokens_details", None)
    cached = _token_count(getattr(details, "cached_tokens", 0))
    prompt_tokens = _token_count(getattr(usage, "prompt_tokens", 0))
    return {
        # Cached prompt tokens are billed at the cache read weight, not the input weight.
        "input_tokens": max(0, prompt_tokens - cached),
        "cache_read_tokens": min(cached, prompt_tokens),
        "output_tokens": _token_count(getattr(usage, "completion_tokens", 0)),
    }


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


def generate_quiz(
    *,
    client: OpenAI,
    model: str,
    index: int,
    chunk: str,
    question_count: int,
    difficulty: str,
    max_output_tokens: int,
    estimated_input_tokens: int = 0,
) -> ChunkResult:
    """Run one provider call. Never raises, so the caller can account for every call.

    Usage is read from the completion before its content is validated, so a
    billed response with unusable content is still recorded.
    """
    try:
        completion = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": PROMPT_QUIZ_GENERATOR},
                {"role": "user", "content": build_prompt(chunk, question_count, difficulty)},
            ],
            response_format=RESPONSE_FORMAT,
            max_completion_tokens=max_output_tokens,
        )
    except APITimeoutError as error:
        # The provider may have processed the prompt without reporting usage: charge its estimate.
        return ChunkResult(index=index, usage={"input_tokens": estimated_input_tokens}, error=type(error).__name__)
    except Exception as error:  # Provider and network errors must not escape the worker pool.
        return ChunkResult(index=index, error=type(error).__name__)

    result = ChunkResult(index=index)
    try:
        result.usage = _usage(completion)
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
