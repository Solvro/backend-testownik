import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from uuid import uuid4

from django.conf import settings

from ai.models import AIProvider, AIUsageScope
from ai.services import check_quota, record_usage

from .chunking import chunk_by_tokens, count_tokens, plan_chunks, split_blocks
from .errors import QuizGenerationInputError, QuizGenerationProviderError, QuizGenerationQuotaExceeded
from .pdf_reading import read_pdf
from .prompts import PROMPT_QUIZ_GENERATOR
from .quiz_generation import ChunkResult, build_quiz, generate_quiz, get_openai_client

logger = logging.getLogger(__name__)

MAX_PROVIDER_CALLS = 8
MAX_PARALLEL_CALLS = 4
USER_PROMPT_OVERHEAD_TOKENS = 50


def generate_quiz_from_pdf(*, user, pdf_file, question_count=10, difficulty="medium") -> dict:
    """Generate a quiz from a PDF without saving it.

    Every provider call is recorded as its own usage event under a server-side
    request id, including calls that fail after the provider reported usage.
    """
    client = get_openai_client()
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

    generation_id = uuid4()
    results: dict[int, ChunkResult] = {}
    failed = False
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_CALLS, len(plan))) as pool:
        futures = [
            pool.submit(
                generate_quiz,
                client=client,
                model=model,
                index=index,
                chunk=chunk,
                question_count=chunk_questions,
                difficulty=difficulty,
            )
            for index, (chunk, chunk_questions) in enumerate(plan)
        ]
        for future in as_completed(futures):
            if future.cancelled():
                continue
            result = future.result()
            results[result.index] = result
            _record_chunk_usage(
                user=user,
                model=model,
                generation_id=generation_id,
                result=result,
                question_count=question_count,
                difficulty=difficulty,
            )
            if result.quiz is None and not failed:
                failed = True
                # Calls that have not started are skipped; running ones finish and are recorded.
                for pending in futures:
                    pending.cancel()

    if failed:
        errors = sorted({result.error for result in results.values() if result.error})
        logger.warning("Quiz generation %s failed for user %s: %s", generation_id, user.pk, ", ".join(errors))
        raise QuizGenerationProviderError("generation_failed", "The quiz could not be generated. Try again later.")

    quiz = build_quiz([results[index].quiz for index in sorted(results)])
    if not quiz["questions"]:
        raise QuizGenerationProviderError("no_questions", "No valid questions could be generated from this PDF.")
    return quiz


def _record_chunk_usage(*, user, model, generation_id, result, question_count, difficulty):
    if not any(result.usage.values()):
        return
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
