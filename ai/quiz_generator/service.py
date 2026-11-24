import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from uuid import uuid4

from django.conf import settings

from ai.models import AIProvider, AIUsageScope, AIUsageSettings
from ai.services import (
    AIUsageAccessDenied,
    _output_token_budget,
    check_quota,
    ensure_ai_access,
    get_pricing,
    record_usage,
)
from users.models import AccountType

from .chunking import chunk_by_tokens, count_tokens, plan_chunks, split_blocks
from .errors import QuizGenerationInputError, QuizGenerationProviderError, QuizGenerationQuotaExceeded
from .pdf_reading import read_pdf
from .prompts import PROMPT_QUIZ_GENERATOR
from .quiz_generation import build_quiz, generate_quiz, get_openai_client, require_api_key

logger = logging.getLogger(__name__)

# All calls run in one wave, so a request lasts about as long as its slowest call.
MAX_PROVIDER_CALLS = 8
USER_PROMPT_OVERHEAD_TOKENS = 50
# Output ceiling per call, reasoning tokens included. A call gets less when the quota cannot cover it,
# and the request is refused when a call would get less than the minimum a usable quiz needs.
MAX_OUTPUT_TOKENS_PER_CALL = 16_000
MIN_OUTPUT_TOKENS_PER_CALL = 2_000


def generate_quiz_from_pdf(*, user, pdf_file, question_count=10, difficulty="medium") -> dict:
    """Generate a quiz from a PDF without saving it.

    Every provider call is recorded as its own usage event under a server-side
    request id, including calls whose output is unusable. The quiz is returned
    when at least one call produced questions.
    """
    require_api_key()
    if user.account_type == AccountType.GUEST:
        raise AIUsageAccessDenied("guest_account")
    ensure_ai_access(user)

    text = read_pdf(pdf_file)
    chunks = chunk_by_tokens(split_blocks(text))
    plan = plan_chunks(chunks, question_count, MAX_PROVIDER_CALLS)
    if not plan:
        raise QuizGenerationInputError("no_text", "The PDF contains no readable text.")

    system_tokens = count_tokens(PROMPT_QUIZ_GENERATOR)
    estimated_input_tokens = sum(
        count_tokens(chunk) + system_tokens + USER_PROMPT_OVERHEAD_TOKENS for chunk, _questions in plan
    )
    decision = check_quota(
        user,
        estimated_input_tokens=estimated_input_tokens,
        scope=AIUsageScope.QUIZ_GENERATION,
        requested_model=settings.OPENAI_QUIZ_MODEL,
        available_providers={AIProvider.OPENAI},
    )
    if not decision["allowed"]:
        raise QuizGenerationQuotaExceeded(decision)
    model = decision["resolved_model"]
    max_output_tokens = _output_tokens_per_call(decision, model, len(plan), estimated_input_tokens)

    generation_id = uuid4()
    results = []
    with get_openai_client() as client, ThreadPoolExecutor(max_workers=len(plan)) as pool:
        futures = [
            pool.submit(
                generate_quiz,
                client=client,
                model=model,
                index=index,
                chunk=chunk,
                question_count=chunk_questions,
                difficulty=difficulty,
                max_output_tokens=max_output_tokens,
            )
            for index, (chunk, chunk_questions) in enumerate(plan)
        ]
        # generate_quiz never raises, and a failed record must not skip the remaining calls.
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            try:
                _record_chunk_usage(
                    user=user,
                    model=model,
                    generation_id=generation_id,
                    result=result,
                    question_count=question_count,
                    difficulty=difficulty,
                )
            except Exception:
                logger.exception("Could not record usage of quiz generation %s chunk %s", generation_id, result.index)

    failed = sorted({result.error for result in results if result.quiz is None})
    if failed:
        logger.warning(
            "Quiz generation %s for user %s: %d of %d calls failed (%s)",
            generation_id,
            user.pk,
            sum(result.quiz is None for result in results),
            len(results),
            ", ".join(failed),
        )
    quizzes = [result.quiz for result in sorted(results, key=lambda result: result.index) if result.quiz is not None]
    if not quizzes:
        raise QuizGenerationProviderError("generation_failed", "The quiz could not be generated. Try again later.")

    quiz = build_quiz(quizzes, question_count)
    if not quiz["questions"]:
        raise QuizGenerationProviderError("no_questions", "No valid questions could be generated from this PDF.")
    return quiz


def _output_tokens_per_call(decision, model, calls, estimated_input_tokens) -> int:
    """Split what the remaining quota can pay for across the planned calls."""
    remaining = [window["remaining"] for window in decision["usage"].values() if window["remaining"] is not None]
    if not decision["limits_enabled"] or not remaining:
        return MAX_OUTPUT_TOKENS_PER_CALL
    budget = _output_token_budget(
        get_pricing(model),
        remaining,
        AIUsageSettings.load().grace_buffer_credits,
        estimated_input_tokens=estimated_input_tokens,
        maximum=MAX_OUTPUT_TOKENS_PER_CALL * calls,
    )
    per_call = min(MAX_OUTPUT_TOKENS_PER_CALL, budget // calls)
    if per_call < MIN_OUTPUT_TOKENS_PER_CALL:
        raise QuizGenerationQuotaExceeded(
            {**decision, "allowed": False, "would_block": True, "exceeded_window": "input"}
        )
    return per_call


def _record_chunk_usage(*, user, model, generation_id, result, question_count, difficulty):
    # Calls that failed without reported usage are still logged, so admin error counts include them.
    record_usage(
        user=user,
        scope=AIUsageScope.QUIZ_GENERATION,
        model=model,
        request_id=f"quiz-generation:{generation_id}:{result.index}",
        finish_reason=result.finish_reason[:100],
        error=result.error,
        metadata={
            "generation_id": str(generation_id),
            "chunk": result.index,
            "question_count": question_count,
            "difficulty": difficulty,
        },
        **result.usage,
    )
