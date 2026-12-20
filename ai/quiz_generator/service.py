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
from django.db import IntegrityError, InterfaceError, OperationalError, connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from ai.models import AIModel, AIQuizGenerationJob, AIQuizGenerationSource, AIUsageScope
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
# would get less than its questions need (see _output_tokens_needed).
MAX_OUTPUT_TOKENS_PER_CALL = 8_000
MIN_OUTPUT_TOKENS_PER_CALL = 2_000
# A Polish question with four answers and an explanation takes about 200 tokens.
OUTPUT_TOKENS_PER_QUESTION = 300
OUTPUT_TOKENS_OVERHEAD = 1_000
# Leaves at least half of the ceiling for reasoning and for longer questions.
MAX_QUESTIONS_PER_CALL = 10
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
        raise AIUsageAccessDenied("guest_not_allowed")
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


def _drop_uploads(jobs) -> None:
    """Forget the uploaded PDFs of these jobs (a queryset or a list of ids); names and sizes stay."""
    AIQuizGenerationSource.objects.filter(job__in=jobs, data__isnull=False).update(data=None)


def stale_jobs_filter(now) -> Q:
    """Active jobs whose worker is gone, or that no worker picked up in time."""
    return Q(status=Status.RUNNING, updated_at__lt=now - STALE_RUNNING_AFTER) | Q(
        status=Status.QUEUED, updated_at__lt=now - STALE_QUEUED_AFTER
    )


def expire_stale_jobs(jobs) -> int:
    """Fail the stale jobs among ``jobs`` (a queryset) and forget their uploads."""
    now = timezone.now()
    stale = list(jobs.filter(stale_jobs_filter(now)).values_list("id", flat=True))
    if not stale:
        return 0
    expired = 0
    for status_, message in (
        (Status.RUNNING, "The generation stopped responding. Try again."),
        (Status.QUEUED, "The generation did not start in time. Try again."),
    ):
        # Repeat the condition: a job may have moved on since it was selected.
        expired += Job.objects.filter(stale_jobs_filter(now), pk__in=stale, status=status_).update(
            status=Status.FAILED,
            stage=Stage.FAILED,
            error_code="expired",
            error_message=message,
            finished_at=now,
            updated_at=now,
        )
    _drop_uploads(Job.objects.filter(pk__in=stale).exclude(status__in=Job.ACTIVE_STATUSES))
    return expired


def _output_tokens_needed(question_count: int) -> int:
    """Output one call needs to answer with this many questions."""
    return max(MIN_OUTPUT_TOKENS_PER_CALL, OUTPUT_TOKENS_OVERHEAD + OUTPUT_TOKENS_PER_QUESTION * question_count)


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

    # Refuse early when not even one call fits the quota; the worker repeats the check with the
    # real calls and input estimate once it has read the PDF.
    decision = check_quota(
        user,
        scope=AIUsageScope.QUIZ_GENERATION,
        requested_model=requested_model or settings.QUIZ_GENERATION_MODEL,
        available_providers=configured_providers(),
        min_output_tokens=_output_tokens_needed(min(question_count, MAX_QUESTIONS_PER_CALL)),
    )
    if not decision["allowed"]:
        raise QuizGenerationQuotaExceeded(decision)

    if requested_model and decision["resolved_model"] != requested_model:
        raise QuizGenerationInputError("model_not_allowed", "The selected model is no longer available.")

    with transaction.atomic():
        # A rename moves the foreign key. Keep the original identifier as well so
        # reusing it for another provider cannot reroute the queued documents.
        admitted = AIModel.objects.select_for_update().filter(
            pk=decision["resolved_model"], provider=decision["resolved_provider"], active=True, deleted_at__isnull=True
        )
        if not admitted.exists():
            raise QuizGenerationInputError("model_not_allowed", "The selected model is no longer available.")
        expire_stale_jobs(Job.objects.filter(user=user))
        try:
            with transaction.atomic():
                job = Job.objects.create(
                    user=user,
                    question_count=question_count,
                    difficulty=difficulty,
                    model_id=decision["resolved_model"],
                    requested_model=decision["resolved_model"],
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


class _JobGone(Exception):
    """The job was expired or deleted while the worker was still on it."""


def _with_reconnect(write):
    """Run a repeatable database write, once more on a new connection if the old one died during the provider calls."""
    try:
        return write()
    except (InterfaceError, OperationalError):
        if connection.in_atomic_block:
            raise
        connection.close_if_unusable_or_obsolete()
        return write()


def run_quiz_generation_job(job_id) -> None:
    """Run one queued job to completion; every outcome is written to the job row."""
    now = timezone.now()
    queued = Job.objects.filter(pk=job_id, status=Status.QUEUED)
    claimed = queued.filter(updated_at__gte=now - STALE_QUEUED_AFTER).update(
        status=Status.RUNNING,
        stage=Stage.READING_PDF,
        progress=PROGRESS[Stage.READING_PDF],
        started_at=now,
        updated_at=now,
    )
    if not claimed:  # Already taken, finished, expired or deleted.
        expire_stale_jobs(queued)
        return

    def report(stage, progress, **fields):
        if stage != Stage.READING_PDF:
            _drop_uploads([job_id])  # The text has been read: the uploads are no longer needed.
        updated = Job.objects.filter(pk=job_id, status=Status.RUNNING).update(
            stage=stage, progress=progress, updated_at=timezone.now(), **fields
        )
        if not updated:
            raise _JobGone

    try:
        job = Job.objects.select_related("user").get(pk=job_id)
        sources = [(source.name, bytes(source.data or b"")) for source in job.sources.order_by("order")]
        quiz = generate_quiz_from_pdfs(
            user=job.user,
            sources=sources,
            question_count=job.question_count,
            difficulty=job.difficulty,
            requested_model=job.requested_model,
            job_id=job_id,
            report=report,
        )
        _with_reconnect(lambda: _save_result(job, quiz))
    except QuizGenerationQuotaExceeded as error:
        if error.decision["exceeded_window"] == "model_unavailable":
            _fail(job_id, "model_unavailable", "No AI model is available for quiz generation right now.")
        else:
            _fail(
                job_id,
                "quota_exceeded",
                "Your AI limit does not cover this quiz.",
                QuotaDecisionSerializer(error.decision).data,
            )
    except AIUsageAccessDenied as error:
        _fail(job_id, error.code, "AI features are not available for this account.")
    except QuizGenerationError as error:
        _fail(job_id, error.code, error.message)
    except _JobGone:
        logger.warning("Quiz generation job %s was expired or deleted before its provider calls", job_id)
    except Exception:
        logger.exception("Quiz generation job %s failed", job_id)
        _fail(job_id, "internal_error", "The quiz could not be generated. Try again later.")
    finally:
        _with_reconnect(lambda: _drop_uploads([job_id]))


def _save_result(job, quiz):
    # Whatever the status: a job expired while its worker was only slow still hands over the paid quiz.
    with transaction.atomic():
        Job.objects.filter(pk=job.pk).update(
            status=Status.SUCCEEDED,
            stage=Stage.DONE,
            progress=PROGRESS[Stage.DONE],
            calls_done=F("calls_total"),  # Reports stop when a job expires, and may fail.
            result=quiz,
            error_code="",
            error_message="",
            error_details=None,
            finished_at=timezone.now(),
            updated_at=timezone.now(),
        )


def _fail(job_id, code, message, details=None):
    _with_reconnect(
        lambda: Job.objects.filter(pk=job_id, status=Status.RUNNING).update(
            status=Status.FAILED,
            stage=Stage.FAILED,
            error_code=code,
            error_message=message,
            error_details=details,
            finished_at=timezone.now(),
            updated_at=timezone.now(),
        )
    )


def _no_report(*_args, **_kwargs):
    pass


def _read_sources(sources, report) -> list[list[str]]:
    """Return the chunks of each PDF, in upload order, read under one shared text budget."""
    documents = []
    chars_left = MAX_TEXT_CHARS
    reading, span = PROGRESS[Stage.READING_PDF], PROGRESS[Stage.CHECKING_QUOTA] - PROGRESS[Stage.READING_PDF]
    for position, (name, data) in enumerate(sources):
        report(Stage.READING_PDF, reading + span * position // len(sources), files_done=position)
        try:
            # An equal share of what is left, so a long first file cannot use up the others' part.
            text = read_pdf(io.BytesIO(data), max_chars=chars_left // (len(sources) - position))
            # Chunks never span two files, so a provider call sees one document at a time.
            chunks = chunk_by_tokens(split_blocks(text))
            if not chunks:
                raise QuizGenerationInputError("no_text", "The PDF contains no readable text.")
        except QuizGenerationInputError as error:
            if len(sources) > 1:  # Say which upload needs fixing.
                raise QuizGenerationInputError(error.code, f"{name}: {error.message}") from error
            raise
        chars_left -= len(text)
        documents.append(chunks)
    return documents


def generate_quiz_from_pdfs(
    *, user, sources, requested_model, job_id, question_count=10, difficulty="medium", report=_no_report
) -> dict:
    """Generate one quiz from one or more PDFs without saving it.

    Every document is covered, the longer ones by more calls (see plan_chunks),
    unless fewer questions than documents are requested. Every provider call is recorded as its
    own usage event under a server-side request id, including calls whose
    output is unusable. The quiz is returned when at least one call produced
    questions.
    """
    _ensure_can_generate(user)  # Again in the worker: access may have changed while queued.

    documents = _read_sources(sources, report)
    report(Stage.CHECKING_QUOTA, PROGRESS[Stage.CHECKING_QUOTA], files_done=len(sources))
    plan = plan_chunks(documents, question_count, MAX_PROVIDER_CALLS, MAX_QUESTIONS_PER_CALL)

    # The system prompt and the response schema are sent with every call.
    fixed_tokens = count_tokens(PROMPT_QUIZ_GENERATOR) + count_tokens(json.dumps(RESPONSE_FORMAT))
    input_tokens = [
        fixed_tokens + count_tokens(build_prompt(chunk, chunk_questions, difficulty)) for chunk, chunk_questions in plan
    ]
    output_needed = [_output_tokens_needed(chunk_questions) for _, chunk_questions in plan]
    decision = check_quota(
        user,
        estimated_input_tokens=sum(input_tokens),
        scope=AIUsageScope.QUIZ_GENERATION,
        requested_model=requested_model,
        available_providers=configured_providers(),
        min_output_tokens=sum(output_needed),
        max_output_tokens=MAX_OUTPUT_TOKENS_PER_CALL * len(plan),
    )
    if not decision["allowed"]:
        raise QuizGenerationQuotaExceeded(decision)
    model = decision["resolved_model"]
    provider = decision["resolved_provider"]
    # Reject both quota fallbacks and an identifier reused after a catalog rename.
    if model != requested_model or not Job.objects.filter(pk=job_id, model_id=model, model__provider=provider).exists():
        raise QuizGenerationInputError("model_unavailable", "The selected model is no longer available.")
    client_factory, generate_quiz = adapter_for(provider)
    # Share the budget by need. check_quota admitted the sum of the needs, so every call gets at least its own.
    budget = decision["suggested_max_output_tokens"]
    max_output_tokens = [
        min(MAX_OUTPUT_TOKENS_PER_CALL, budget * needed // sum(output_needed)) for needed in output_needed
    ]

    generating = PROGRESS[Stage.GENERATING]
    span = PROGRESS[Stage.FINISHING] - generating
    report(Stage.GENERATING, generating, calls_total=len(plan), calls_done=0)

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
                max_output_tokens=max_output_tokens[index],
                estimated_usage={"input_tokens": input_tokens[index], "output_tokens": output_needed[index]},
            ): index
            for index, (chunk, chunk_questions) in enumerate(plan)
        }
        # No unexpected worker error, failed record or failed progress report may skip the remaining calls.
        for future in as_completed(futures):
            try:
                result = future.result()
            except Exception as error:
                logger.exception("Quiz generation %s chunk %s raised", generation_id, futures[future])
                result = ChunkResult(index=futures[future], error=type(error).__name__)
            results.append(result)
            try:
                _record_chunk_usage(
                    job_id=job_id,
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
            _report_quietly(
                report,
                Stage.GENERATING,
                generating + span * len(results) // len(plan),
                calls_done=len(results),
            )

    _report_quietly(report, Stage.FINISHING, PROGRESS[Stage.FINISHING])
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


def _report_quietly(report, *args, **fields):
    """Report progress after the provider calls were made: nothing here may lose their usage or their quiz."""
    try:
        report(*args, **fields)
    except _JobGone:
        pass  # The calls are already paid for: go on recording them, and _save_result still stores the quiz.
    except Exception:
        logger.exception("Could not report quiz generation progress")


def _record_chunk_usage(*, job_id, user, model, provider, generation_id, result, question_count, difficulty):
    # Calls that failed without reported usage are still logged, so admin error counts include them.
    metadata = {
        "generation_id": str(generation_id),
        "provider": provider,
        "chunk": result.index,
        "question_count": question_count,
        "difficulty": difficulty,
    }
    if result.usage_estimated:
        metadata["usage_estimated"] = True

    @transaction.atomic
    def write():
        # Catalog edits lock the model before moving its foreign keys. Follow the
        # job's current key even when a late result arrives after expiry.
        AIModel.objects.select_for_update().filter(pk=model).exists()
        current_model = Job.objects.filter(pk=job_id).values_list("model_id", flat=True).first()
        record_usage(
            user=user,
            scope=AIUsageScope.QUIZ_GENERATION,
            model=current_model or model,
            request_id=f"quiz-generation:{generation_id}:{result.index}",
            finish_reason=result.finish_reason[:100],
            error=result.error,
            metadata=metadata,
            **result.usage,
        )

    # The request id makes the write repeatable: a second attempt cannot charge twice.
    _with_reconnect(write)
