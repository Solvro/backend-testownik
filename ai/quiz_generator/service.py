"""PDF-to-quiz generation as a background job.

The request (`start_quiz_generation`) runs only cheap checks, stores the upload
on a job row and queues it. The worker (`run_quiz_generation_job`) reads the
PDF, makes the provider calls and reports its stage and progress on the row,
which the client polls.
"""

import hashlib
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from ai.models import AIQuizGenerationJob, AIQuizGenerationSource, AIUsageScope
from ai.serializers import QuotaDecisionSerializer
from ai.services import AIUsageAccessDenied, available_models_for_user, check_quota, ensure_ai_access, record_usage
from users.account_levels import get_effective_account_level
from users.models import AccountLevel, AccountType, UserSettings

from .chunking import chunk_by_tokens, count_tokens, plan_chunks, split_blocks
from .errors import (
    QuizGenerationError,
    QuizGenerationInProgress,
    QuizGenerationInputError,
    QuizGenerationProviderError,
    QuizGenerationQuotaExceeded,
)
from .pdf_reading import HEADER_SEARCH_BYTES, MAX_TEXT_CHARS, read_pdf
from .prompts import PROMPT_QUIZ_GENERATOR
from .providers import adapter_for, configured_providers, require_configured_provider
from .quiz_generation import ChunkResult, build_prompt, build_quiz
from .quiz_schema import RESPONSE_FORMAT

logger = logging.getLogger(__name__)

Job = AIQuizGenerationJob
Stage = AIQuizGenerationJob.Stage
Status = AIQuizGenerationJob.Status

# All calls run in one wave, so a job lasts about as long as its slowest call.
MAX_PROVIDER_CALLS = 8
# Output ceiling per call, reasoning tokens included, sized to finish within the provider timeout.
# A call gets less when the quota cannot cover it, and check_quota refuses the request when a call
# would get less than the minimum a usable quiz needs.
MAX_OUTPUT_TOKENS_PER_CALL = 8_000
MIN_OUTPUT_TOKENS_PER_CALL = 2_000
# Accounts that may choose the model; everyone else gets QUIZ_GENERATION_MODEL.
MODEL_CHOICE_LEVELS = (AccountLevel.SILVER, AccountLevel.GOLD)

# A running job reports progress at least once per provider call (at most ~2.5 minutes), so one
# silent for longer lost its worker. A queued job that long means the worker is down or swamped.
STALE_RUNNING_AFTER = timedelta(minutes=10)
STALE_QUEUED_AFTER = timedelta(minutes=30)

# Progress milestones (0–100) for each stage; generation fills the range between them.
PROGRESS = {
    Stage.QUEUED: 0,
    Stage.READING_PDF: 5,
    Stage.CHECKING_QUOTA: 20,
    Stage.GENERATING: 25,
    Stage.FINISHING: 95,
    Stage.DONE: 100,
}


# Request side


def _ensure_can_generate(user):
    require_configured_provider()
    if user.account_type == AccountType.GUEST:
        raise AIUsageAccessDenied("guest_account")
    ensure_ai_access(user)


def resolve_requested_model(user, requested: str | None) -> str:
    """Return the model id the user may use for quiz generation.

    Silver and gold accounts may pick any active model their level allows from a provider
    quiz generation is configured for, either in the request or through their saved model
    preference; other accounts, and a saved preference that does not fit, fall back to
    QUIZ_GENERATION_MODEL.
    """
    if get_effective_account_level(user) not in MODEL_CHOICE_LEVELS:
        return ""
    allowed = set(
        available_models_for_user(user).filter(provider__in=configured_providers()).values_list("model", flat=True)
    )
    if requested:
        if requested not in allowed:
            raise QuizGenerationInputError(
                "model_not_allowed", "This model is not available for quiz generation on your account."
            )
        return requested
    try:
        preferred = user.settings.default_ai_model_id
    except UserSettings.DoesNotExist:
        preferred = None
    return preferred if preferred in allowed else ""


def _model_for(job) -> str:
    return job.requested_model or settings.QUIZ_GENERATION_MODEL


def _drop_uploads(jobs) -> None:
    """Forget the uploaded PDFs of these jobs (a queryset or a list of ids); names and sizes stay."""
    AIQuizGenerationSource.objects.filter(job__in=jobs, data__isnull=False).update(data=None)


def _expire_stale_jobs(user):
    now = timezone.now()
    for status_, threshold, message in (
        (Status.RUNNING, STALE_RUNNING_AFTER, "The generation stopped responding. Try again."),
        (Status.QUEUED, STALE_QUEUED_AFTER, "The generation did not start in time. Try again."),
    ):
        stale = list(
            Job.objects.filter(user=user, status=status_, updated_at__lt=now - threshold).values_list("id", flat=True)
        )
        if stale:
            Job.objects.filter(pk__in=stale).update(
                status=Status.FAILED,
                stage=Stage.FAILED,
                error_code="expired",
                error_message=message,
                finished_at=now,
                updated_at=now,
            )
            _drop_uploads(stale)


def _read_uploads(pdf_files) -> list[tuple[str, bytes]]:
    """Read the uploads in order, check each looks like a PDF and skip exact duplicates."""
    uploads, seen = [], set()
    for pdf_file in pdf_files:
        name = (getattr(pdf_file, "name", "") or "")[:255]
        data = pdf_file.read()
        if b"%PDF-" not in data[:HEADER_SEARCH_BYTES]:
            raise QuizGenerationInputError("invalid_pdf", f"{name or 'The uploaded file'} is not a PDF.")
        digest = hashlib.sha256(data).digest()
        if digest not in seen:
            seen.add(digest)
            uploads.append((name, data))
    return uploads


def start_quiz_generation(*, user, pdf_files, question_count, difficulty, model=None) -> AIQuizGenerationJob:
    """Validate what is cheap to validate now, store the uploads and queue the job."""
    _ensure_can_generate(user)
    requested_model = resolve_requested_model(user, model)
    uploads = _read_uploads(pdf_files)

    # Refuse early when not even one minimal call fits the quota; the worker repeats the
    # check with the real input estimate once it has read the PDF.
    decision = check_quota(
        user,
        scope=AIUsageScope.QUIZ_GENERATION,
        requested_model=requested_model or settings.QUIZ_GENERATION_MODEL,
        available_providers=configured_providers(),
        min_output_tokens=MIN_OUTPUT_TOKENS_PER_CALL,
    )
    if not decision["allowed"]:
        raise QuizGenerationQuotaExceeded(decision)

    with transaction.atomic():
        _expire_stale_jobs(user)
        try:
            with transaction.atomic():
                job = Job.objects.create(
                    user=user,
                    question_count=question_count,
                    difficulty=difficulty,
                    requested_model=requested_model,
                    files_total=len(uploads),
                )
                AIQuizGenerationSource.objects.bulk_create(
                    AIQuizGenerationSource(job=job, order=order, name=name, size=len(data), data=data)
                    for order, (name, data) in enumerate(uploads)
                )
        except IntegrityError as error:
            active = Job.objects.filter(user=user, status__in=Job.ACTIVE_STATUSES).values_list("id", flat=True).first()
            raise QuizGenerationInProgress(active) from error
        transaction.on_commit(lambda: _enqueue(job.id))
    return job


def _enqueue(job_id):
    from ai.tasks import generate_quiz_task

    try:
        generate_quiz_task.enqueue(str(job_id))
    except Exception:
        logger.exception("Could not queue quiz generation job %s", job_id)
        _drop_uploads([job_id])
        Job.objects.filter(pk=job_id, status=Status.QUEUED).update(
            status=Status.FAILED,
            stage=Stage.FAILED,
            error_code="queue_unavailable",
            error_message="Quiz generation is temporarily unavailable.",
            finished_at=timezone.now(),
            updated_at=timezone.now(),
        )


# Worker side


def run_quiz_generation_job(job_id) -> None:
    """Run one queued job to completion; every outcome is written to the job row."""
    claimed = Job.objects.filter(pk=job_id, status=Status.QUEUED).update(
        status=Status.RUNNING,
        stage=Stage.READING_PDF,
        progress=PROGRESS[Stage.READING_PDF],
        started_at=timezone.now(),
        updated_at=timezone.now(),
    )
    if not claimed:  # Already taken, finished, expired or deleted.
        return
    job = Job.objects.select_related("user").get(pk=job_id)

    def report(stage, progress, **fields):
        if stage != Stage.READING_PDF:
            _drop_uploads([job.pk])  # The text has been read: the uploads are no longer needed.
        Job.objects.filter(pk=job.pk).update(stage=stage, progress=progress, updated_at=timezone.now(), **fields)

    sources = [(source.name, bytes(source.data or b"")) for source in job.sources.order_by("order")]
    try:
        quiz = generate_quiz_from_pdfs(
            user=job.user,
            sources=sources,
            question_count=job.question_count,
            difficulty=job.difficulty,
            requested_model=_model_for(job),
            report=report,
        )
    except QuizGenerationQuotaExceeded as error:
        _fail(
            job,
            "quota_exceeded",
            "Your AI limit does not cover this quiz.",
            QuotaDecisionSerializer(error.decision).data,
        )
    except AIUsageAccessDenied as error:
        _fail(job, error.code, "AI features are not available for this account.")
    except QuizGenerationError as error:
        _fail(job, error.code, error.message)
    except Exception:
        logger.exception("Quiz generation job %s failed", job.pk)
        _fail(job, "internal_error", "The quiz could not be generated. Try again later.")
    else:
        Job.objects.filter(pk=job.pk).update(
            status=Status.SUCCEEDED,
            stage=Stage.DONE,
            progress=PROGRESS[Stage.DONE],
            result=quiz,
            finished_at=timezone.now(),
            updated_at=timezone.now(),
        )
    finally:
        _drop_uploads([job.pk])


def _fail(job, code, message, details=None):
    Job.objects.filter(pk=job.pk).update(
        status=Status.FAILED,
        stage=Stage.FAILED,
        error_code=code,
        error_message=message,
        error_details=details,
        finished_at=timezone.now(),
        updated_at=timezone.now(),
    )


def _no_report(*_args, **_kwargs):
    pass


def _read_sources(sources, report) -> list[str]:
    """Chunk each PDF on its own, in upload order, under one shared text budget."""
    chunks = []
    chars_left = MAX_TEXT_CHARS
    reading, span = PROGRESS[Stage.READING_PDF], PROGRESS[Stage.CHECKING_QUOTA] - PROGRESS[Stage.READING_PDF]
    for position, (name, data) in enumerate(sources):
        report(Stage.READING_PDF, reading + span * position // len(sources), files_done=position)
        if chars_left <= 0:
            break
        try:
            text = read_pdf(io.BytesIO(data), max_chars=chars_left)
        except QuizGenerationInputError as error:
            if len(sources) > 1:  # Say which upload needs fixing.
                raise QuizGenerationInputError(error.code, f"{name}: {error.message}") from error
            raise
        chars_left -= len(text)
        # Chunks never span two files, so a provider call sees one document at a time.
        chunks.extend(chunk_by_tokens(split_blocks(text)))
    return chunks


def generate_quiz_from_pdfs(
    *, user, sources, question_count=10, difficulty="medium", requested_model=None, report=_no_report
) -> dict:
    """Generate one quiz from one or more PDFs without saving it.

    Chunks are sampled evenly across all uploads, so each document is covered
    roughly in proportion to its length. Every provider call is recorded as its
    own usage event under a server-side request id, including calls whose
    output is unusable. The quiz is returned when at least one call produced
    questions.
    """
    _ensure_can_generate(user)  # Again in the worker: access may have changed while queued.

    chunks = _read_sources(sources, report)
    report(Stage.CHECKING_QUOTA, PROGRESS[Stage.CHECKING_QUOTA], files_done=len(sources))
    plan = plan_chunks(chunks, question_count, MAX_PROVIDER_CALLS)
    if not plan:
        raise QuizGenerationInputError("no_text", "The PDFs contain no readable text.")

    # The system prompt and the response schema are sent with every call.
    fixed_tokens = count_tokens(PROMPT_QUIZ_GENERATOR) + count_tokens(json.dumps(RESPONSE_FORMAT))
    input_tokens = [
        fixed_tokens + count_tokens(build_prompt(chunk, chunk_questions, difficulty)) for chunk, chunk_questions in plan
    ]
    decision = check_quota(
        user,
        estimated_input_tokens=sum(input_tokens),
        scope=AIUsageScope.QUIZ_GENERATION,
        requested_model=requested_model or settings.QUIZ_GENERATION_MODEL,
        available_providers=configured_providers(),
        min_output_tokens=MIN_OUTPUT_TOKENS_PER_CALL * len(plan),
        max_output_tokens=MAX_OUTPUT_TOKENS_PER_CALL * len(plan),
    )
    if not decision["allowed"]:
        raise QuizGenerationQuotaExceeded(decision)
    model = decision["resolved_model"]
    provider = decision["resolved_provider"]
    client_factory, generate_quiz = adapter_for(provider)
    max_output_tokens = min(MAX_OUTPUT_TOKENS_PER_CALL, decision["suggested_max_output_tokens"] // len(plan))

    generating = PROGRESS[Stage.GENERATING]
    span = PROGRESS[Stage.FINISHING] - generating
    report(Stage.GENERATING, generating, model_id=model, calls_total=len(plan), calls_done=0)

    generation_id = uuid4()
    results = []
    with client_factory() as client, ThreadPoolExecutor(max_workers=len(plan)) as pool:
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
                    provider=provider,
                    generation_id=generation_id,
                    result=result,
                    question_count=question_count,
                    difficulty=difficulty,
                )
            except Exception:
                logger.exception("Could not record usage of quiz generation %s chunk %s", generation_id, result.index)
            report(
                Stage.GENERATING,
                generating + span * len(results) // len(plan),
                calls_done=len(results),
            )

    report(Stage.FINISHING, PROGRESS[Stage.FINISHING])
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


def _record_chunk_usage(*, user, model, provider, generation_id, result, question_count, difficulty):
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
            "provider": provider,
            "chunk": result.index,
            "question_count": question_count,
            "difficulty": difficulty,
        },
        **result.usage,
    )
