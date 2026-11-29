import os
from uuid import uuid4

from django.conf import settings
from openai import OpenAI

from ai.models import AIModel

from .prompts import PROMPT_QUIZ_GENERATOR
from .quiz_schema import Quiz


def get_openai_client() -> OpenAI:
    api_key = getattr(settings, "OPENAI_API_KEY", os.getenv("OPENAI_API_KEY"))
    return OpenAI(api_key=api_key)


class QuizGenerationError(ValueError):
    """Error shown to the user."""


def get_quiz_model() -> AIModel:
    model_name = getattr(settings, "OPENAI_QUIZ_MODEL", "gpt-5.6-luna")

    try:
        return AIModel.objects.get(
            model=model_name,
            active=True,
            deleted_at__isnull=True,
        )
    except AIModel.DoesNotExist:
        raise QuizGenerationError("Quiz generation is currently unavailable.") from None


def generate_quiz(
    chunk: str,
    question_count: int = 3,
    difficulty: str = "medium",
    client: OpenAI | None = None,
    ai_model: AIModel | None = None,
) -> tuple[Quiz, dict]:
    client = client or get_openai_client()
    ai_model = ai_model or get_quiz_model()

    prompt = f"""
Generate quiz strictly from this content:
question_count: {question_count}
difficulty: {difficulty}

content:
{chunk}
"""

    response = client.beta.chat.completions.parse(
        model=ai_model.model,
        messages=[
            {"role": "system", "content": PROMPT_QUIZ_GENERATOR},
            {"role": "user", "content": prompt},
        ],
        response_format=Quiz,
    )

    details = getattr(response.usage, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", 0) or 0

    usage_info = {
        "model": ai_model.model,
        "input_tokens": response.usage.prompt_tokens - cached,
        "output_tokens": response.usage.completion_tokens,
        "cache_read_tokens": cached,
    }

    return response.choices[0].message.parsed, usage_info


def fix_quiz(quiz: dict) -> dict:
    return {
        **quiz,
        "questions": [
            {
                **q,
                "id": str(uuid4()),
                "order": i + 1,
                "answers": [
                    {
                        **a,
                        "id": str(uuid4()),
                        "order": j + 1,
                    }
                    for j, a in enumerate(q.get("answers", []))
                ],
            }
            for i, q in enumerate(quiz.get("questions", []))
        ],
    }
