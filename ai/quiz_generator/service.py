import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from uuid import uuid4

from django.conf import settings

from ai.models import AIProvider, AIUsageScope
from ai.services import AIUsageAccessDenied, check_quota, ensure_ai_access, record_usage
from users.models import AccountType

from .chunking import chunk_by_tokens, count_tokens, plan_chunks, split_blocks
from .errors import QuizGenerationInputError, QuizGenerationProviderError, QuizGenerationQuotaExceeded
from .pdf_reading import read_pdf
from .prompts import PROMPT_QUIZ_GENERATOR
from .quiz_generation import ChunkResult, build_prompt, build_quiz, generate_quiz, get_openai_client, require_api_key
from .quiz_schema import RESPONSE_FORMAT

logger = logging.getLogger(__name__)

# All calls run in one wave, so a request lasts about as long as its slowest call.
MAX_PROVIDER_CALLS = 8
# Output ceiling per call, reasoning tokens included, sized to finish within the provider timeout.
# A call gets less when the quota cannot cover it, and check_quota refuses the request when a call
# would get less than the minimum a usable quiz needs.
MAX_OUTPUT_TOKENS_PER_CALL = 8_000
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

    # The system prompt and the response schema are sent with every call.
    fixed_tokens = count_tokens(PROMPT_QUIZ_GENERATOR) + count_tokens(json.dumps(RESPONSE_FORMAT))
    input_tokens = [
        fixed_tokens + count_tokens(build_prompt(chunk, chunk_questions, difficulty)) for chunk, chunk_questions in plan
    ]
    decision = check_quota(
        user,
        estimated_input_tokens=sum(input_tokens),
        scope=AIUsageScope.QUIZ_GENERATION,
        requested_model=settings.OPENAI_QUIZ_MODEL,
        available_providers={AIProvider.OPENAI},
        min_output_tokens=MIN_OUTPUT_TOKENS_PER_CALL * len(plan),
        max_output_tokens=MAX_OUTPUT_TOKENS_PER_CALL * len(plan),
    )
    if not decision["allowed"]:
        raise QuizGenerationQuotaExceeded(decision)
    model = decision["resolved_model"]
    max_output_tokens = min(MAX_OUTPUT_TOKENS_PER_CALL, decision["suggested_max_output_tokens"] // len(plan))

    generation_id = uuid4()
    results = []
    with get_openai_client() as client, ThreadPoolExecutor(max_workers=len(plan)) as pool:
        futures = {
            pool.submit(
                generate_quiz,
                client=client,
                model=model,
                index=index,
                chunk=chunk,
                question_count=chunk_questions,
                difficulty=difficulty,
                max_output_tokens=max_output_tokens,
                estimated_input_tokens=input_tokens[index],
            ): index
            for index, (chunk, chunk_questions) in enumerate(plan)
        }
        # Neither an unexpected worker error nor a failed record may skip the remaining calls.
        for future in as_completed(futures):
            try:
                result = future.result()
            except Exception as error:
                logger.exception("Quiz generation %s chunk %s raised", generation_id, futures[future])
                result = ChunkResult(index=futures[future], error=type(error).__name__)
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
