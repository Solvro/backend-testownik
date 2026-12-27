import io
import subprocess
import time
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import anthropic
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DataError, OperationalError
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from openai import APIConnectionError, APITimeoutError
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from rest_framework.test import APIClient, APITestCase

from ai.models import (
    AIAccountLimit,
    AIModel,
    AIQuizGenerationJob,
    AIQuizGenerationSource,
    AIUsageEvent,
    AIUsageScope,
    AIUsageSettings,
)
from ai.quiz_generator.chunking import chunk_by_tokens, count_tokens, plan_chunks
from ai.quiz_generator.errors import QuizGenerationInputError, QuizGenerationUnavailable
from ai.quiz_generator.pdf_reading import extraction_result, read_pdf
from ai.quiz_generator.quiz_schema import Answer, Question, Quiz
from ai.quiz_generator.service import _with_reconnect, run_quiz_generation_job
from users.models import AccountLevel, AccountLevelGrant, AccountLevelGrantSource, AccountType, User, UserSettings

URL = "/api/ai/quiz-generation/"


def make_pdf(*pages: str | bytes) -> bytes:
    """Build a small, valid PDF whose pages hold the given text, or a raw content stream given as bytes."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", None, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    page_ids = []
    for text in pages:
        if isinstance(text, bytes):
            stream = text
        else:
            escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("latin-1")
            stream = b"BT /F1 12 Tf 72 720 Td (" + escaped + b") Tj ET"
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
        content_id = len(objects)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % content_id
        )
        page_ids.append(len(objects))
    kids = b" ".join(b"%d 0 R" % page_id for page_id in page_ids)
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_ids))

    output = io.BytesIO()
    output.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(output.tell())
        output.write(b"%d 0 obj\n%s\nendobj\n" % (number, body))
    xref = output.tell()
    output.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        output.write(b"%010d 00000 n \n" % offset)
    output.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return output.getvalue()


def grant_level(user, level):
    AccountLevelGrant.objects.create(user=user, level=level, source=AccountLevelGrantSource.ADMIN)
    user.refresh_from_db()  # Drops the level cached on the instance.


def pdf_upload(content: bytes | None = None, name="notes.pdf"):
    return SimpleUploadedFile(name, content or make_pdf("Fotosynteza zachodzi w chloroplastach."), "application/pdf")


def answer(text, is_correct=False):
    return Answer(text=text, is_correct=is_correct)


def question(text="Gdzie zachodzi fotosynteza?", *, multiple=False, answers=None, explanation="W chloroplastach."):
    return Question(
        text=text,
        explanation=explanation,
        multiple=multiple,
        answers=answers or [answer("W chloroplastach", True), answer("W mitochondriach")],
    )


def generated_quiz(*, questions=None, title="Fotosynteza") -> Quiz:
    return Quiz(title=title, description="Quiz o fotosyntezie", questions=questions or [question()])


def completion(
    quiz=None,
    *,
    content=None,
    prompt_tokens=1000,
    cached_tokens=200,
    completion_tokens=300,
    refusal=None,
    finish_reason="stop",
    choices=True,
):
    message = SimpleNamespace(
        content=content if content is not None else (quiz.model_dump_json() if quiz else None),
        refusal=refusal,
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason=finish_reason, message=message)] if choices else [],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached_tokens),
        ),
    )


def two_chapter_pdf():
    return make_pdf(*(f"Rozdzial {index}. " + "Tresc rozdzialu o fotosyntezie. " * 8 for index in range(2)))


INLINE_TASKS = {
    "default": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend"},
    "background": {"BACKEND": "django.tasks.backends.immediate.ImmediateBackend", "QUEUES": ["images", "ai"]},
}


@override_settings(
    OPENAI_API_KEY="test-key", QUIZ_GENERATION_MODEL="gpt-5.6-luna", ANTHROPIC_API_KEY="", TASKS=INLINE_TASKS
)
class QuizGenerationAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            email="generator@example.com",
            account_type=AccountType.EMAIL,
        )
        self.client.force_authenticate(self.user)
        self.openai = MagicMock()
        self.openai.__enter__.return_value = self.openai
        self.create = self.openai.chat.completions.create
        self.create.return_value = completion(generated_quiz())
        patcher = patch("ai.quiz_generator.providers.openai_client", return_value=self.openai)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, **data):
        """POST the upload; the inline task backend runs the job once the request commits."""
        uploads = data.pop("pdf_files", None) or pdf_upload()
        payload = {
            "pdf_files": uploads if isinstance(uploads, list) else [uploads],
            "question_count": 1,
            "difficulty": "easy",
            **data,
        }
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(URL, payload, format="multipart")

    def generate(self, **data) -> dict:
        response = self.post(**data)
        self.assertEqual(response.status_code, 202, response.data)
        return self.client.get(f"{URL}{response.data['id']}/").data

    def succeeded(self, **data) -> dict:
        job = self.generate(**data)
        self.assertEqual(job["status"], "succeeded", job)
        return job["result"]

    def failed(self, code, **data) -> dict:
        job = self.generate(**data)
        self.assertEqual(job["status"], "failed", job)
        self.assertEqual(job["error"]["code"], code, job)
        return job

    def enable_limits(self, *, session=50000, weekly=250000, grace=0, level=AccountLevel.BASIC):
        AIUsageSettings.objects.filter(pk=1).update(
            limits_enabled=True, staff_bypass_limits=False, grace_buffer_credits=grace
        )
        AIAccountLimit.objects.filter(account_type=AccountType.EMAIL, account_level=level).update(
            credits_session=session, credits_weekly=weekly
        )

    def events(self):
        return AIUsageEvent.objects.filter(user=self.user)

    def set_level(self, level):
        grant_level(self.user, level)

    def model_used(self):
        return self.create.call_args.kwargs["model"]

    # Access (checked before the job is queued)

    def test_requires_authentication(self):
        self.client.force_authenticate(None)

        response = self.post()

        self.assertEqual(response.status_code, 401)
        self.create.assert_not_called()

    def test_guest_account_is_rejected_before_a_job_is_created(self):
        self.client.force_authenticate(User.objects.create_guest_user())

        response = self.post()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["errors"][0]["code"], "guest_not_allowed")
        self.assertFalse(AIQuizGenerationJob.objects.exists())

    def test_user_who_disabled_ai_is_rejected_before_a_job_is_created(self):
        UserSettings.objects.create(user=self.user, ai_disabled=True)

        response = self.post()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["errors"][0]["code"], "ai_disabled")
        self.assertFalse(AIQuizGenerationJob.objects.exists())

    def test_missing_api_key_returns_service_unavailable(self):
        with override_settings(OPENAI_API_KEY=""):
            response = self.post()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["errors"][0]["code"], "not_configured")
        self.assertFalse(AIQuizGenerationJob.objects.exists())

    def test_ai_disabled_while_queued_fails_the_job(self):
        with patch("ai.quiz_generator.service._enqueue"):
            job_id = self.post().data["id"]
        UserSettings.objects.create(user=self.user, ai_disabled=True)

        run_quiz_generation_job(job_id)

        job = AIQuizGenerationJob.objects.get(pk=job_id)
        self.assertEqual((job.status, job.error_code), ("failed", "ai_disabled"))
        self.create.assert_not_called()

    # Jobs

    def test_post_queues_a_job_and_polling_returns_the_quiz(self):
        with patch("ai.quiz_generator.service._enqueue") as enqueue:
            response = self.post()

        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(
            (response.data["status"], response.data["stage"], response.data["progress"]), ("queued", "queued", 0)
        )
        enqueue.assert_called_once()
        job = AIQuizGenerationJob.objects.get(pk=response.data["id"])
        self.assertTrue(bytes(job.sources.get().data).startswith(b"%PDF-"))

        run_quiz_generation_job(job.pk)

        polled = self.client.get(f"{URL}{job.pk}/").data
        self.assertEqual((polled["status"], polled["stage"], polled["progress"]), ("succeeded", "done", 100))
        self.assertEqual((polled["calls_done"], polled["calls_total"]), (1, 1))
        self.assertEqual(polled["model"], "gpt-5.6-luna")
        self.assertEqual(polled["result"]["title"], "Fotosynteza")
        self.assertIsNone(polled["error"])

    def test_progress_is_reported_while_generating_and_the_upload_is_dropped(self):
        from ai.quiz_generator import service

        seen = []
        record = service._record_chunk_usage

        def observe(**kwargs):
            job = AIQuizGenerationJob.objects.get(user=self.user)
            seen.append((job.status, job.stage, job.progress, job.calls_total, job.sources.get().data))
            return record(**kwargs)

        with patch("ai.quiz_generator.service._record_chunk_usage", side_effect=observe):
            self.succeeded()

        [(status_, stage, progress, calls_total, pdf)] = seen
        self.assertEqual((status_, stage, calls_total), ("running", "generating", 1))
        self.assertTrue(25 <= progress < 95)
        self.assertIsNone(pdf)
        self.assertIsNone(AIQuizGenerationJob.objects.get(user=self.user).sources.get().data)

    def test_upload_is_dropped_when_the_job_fails(self):
        self.failed("invalid_pdf", pdf_files=pdf_upload(b"%PDF-1.4\n1 0 obj << /Type /Catalog"))

        self.assertIsNone(AIQuizGenerationJob.objects.get(user=self.user).sources.get().data)

    def test_only_one_generation_runs_per_user(self):
        with patch("ai.quiz_generator.service._enqueue"):
            first = self.post()
            second = self.post()

        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.data["code"], "generation_in_progress")
        self.assertEqual(str(second.data["job_id"]), first.data["id"])

    def test_a_stale_job_does_not_block_a_new_one(self):
        with patch("ai.quiz_generator.service._enqueue"):
            stale_id = self.post().data["id"]
        AIQuizGenerationJob.objects.filter(pk=stale_id).update(
            status="running", updated_at=timezone.now() - timedelta(minutes=11)
        )

        self.succeeded()

        stale = AIQuizGenerationJob.objects.get(pk=stale_id)
        self.assertEqual((stale.status, stale.error_code), ("failed", "expired"))

    def stale_job(self, *, status="running", age=timedelta(minutes=11)):
        with patch("ai.quiz_generator.service._enqueue"):
            job_id = self.post().data["id"]
        moment = timezone.now() - age
        AIQuizGenerationJob.objects.filter(pk=job_id).update(status=status, updated_at=moment, created_at=moment)
        return job_id

    def test_polling_fails_a_job_whose_worker_is_gone(self):
        job_id = self.stale_job()

        job = self.client.get(f"{URL}{job_id}/").data

        self.assertEqual((job["status"], job["stage"], job["error"]["code"]), ("failed", "failed", "expired"))
        self.assertFalse(AIQuizGenerationSource.objects.filter(data__isnull=False).exists())

    def test_listing_fails_a_job_that_was_never_picked_up(self):
        self.stale_job(status="queued", age=timedelta(minutes=31))

        self.assertEqual([job["status"] for job in self.client.get(URL).data], ["failed"])

    def test_worker_expires_old_upload_before_generation(self):
        job_id = self.stale_job(status="queued", age=timedelta(minutes=31))

        run_quiz_generation_job(job_id)

        job = AIQuizGenerationJob.objects.get(pk=job_id)
        self.assertEqual((job.status, job.error_code), ("failed", "expired"))
        self.assertIsNone(job.sources.get().data)
        self.create.assert_not_called()

    def test_polling_leaves_a_live_job_alone(self):
        job_id = self.stale_job(status="queued", age=timedelta(minutes=29))

        self.assertEqual(self.client.get(f"{URL}{job_id}/").data["status"], "queued")

    def test_prune_expires_abandoned_jobs_and_deletes_old_ones(self):
        old = self.stale_job(age=timedelta(days=8))
        call_command("prune_ai_usage", verbosity=0)
        self.assertFalse(AIQuizGenerationJob.objects.filter(pk=old).exists())

        recent = self.stale_job(age=timedelta(days=1))
        call_command("prune_ai_usage", dry_run=True, verbosity=0)
        self.assertEqual(AIQuizGenerationJob.objects.get(pk=recent).status, "running")

        call_command("prune_ai_usage", verbosity=0)
        job = AIQuizGenerationJob.objects.get(pk=recent)
        self.assertEqual((job.status, job.error_code), ("failed", "expired"))
        self.assertIsNone(job.sources.get().data)

    def test_a_slow_worker_still_hands_over_the_quiz_of_an_expired_job(self):
        from ai.quiz_generator import service

        record = service._record_chunk_usage

        def expire_then_record(**kwargs):
            AIQuizGenerationJob.objects.update(updated_at=timezone.now() - timedelta(minutes=11))
            service.expire_stale_jobs(AIQuizGenerationJob.objects.all())
            return record(**kwargs)

        with patch("ai.quiz_generator.service._record_chunk_usage", side_effect=expire_then_record):
            job = self.generate()

        self.assertEqual((job["status"], job["stage"], job["error"]), ("succeeded", "done", None))
        self.assertEqual((job["calls_done"], job["calls_total"]), (1, 1))
        self.assertEqual(AIQuizGenerationJob.objects.get().error_code, "")

    def test_a_job_expired_while_reading_makes_no_provider_calls(self):
        def expire(*_args, **_kwargs):
            AIQuizGenerationJob.objects.update(status="failed", error_code="expired")
            return "Fotosynteza zachodzi w chloroplastach."

        with patch("ai.quiz_generator.service.read_pdf", side_effect=expire):
            self.failed("expired")

        self.create.assert_not_called()

    def test_a_result_that_cannot_be_saved_fails_the_job(self):
        with patch("ai.quiz_generator.service._save_result", side_effect=DataError("unsupported")):
            self.failed("internal_error")

    def test_started_generations_are_throttled_across_processes(self):
        for _ in range(5):
            self.assertEqual(self.post().status_code, 202)
            cache.clear()  # Another process has its own cache.

        for _ in range(5):  # Refused retries must not prolong the wait.
            response = self.post()
            self.assertEqual(response.status_code, 429)
            self.assertTrue(0 < int(response["Retry-After"]) <= 60)

        AIQuizGenerationJob.objects.update(created_at=timezone.now() - timedelta(minutes=2))
        self.assertEqual(self.post().status_code, 202)

    def test_queue_failure_fails_the_job(self):
        with patch("ai.tasks.generate_quiz_task") as task:
            task.enqueue.side_effect = RuntimeError("down")
            response = self.post()

        job = self.client.get(f"{URL}{response.data['id']}/").data
        self.assertEqual((job["status"], job["error"]["code"]), ("failed", "queue_unavailable"))

    def test_unexpected_error_fails_the_job(self):
        with patch("ai.quiz_generator.service.read_pdf", side_effect=RuntimeError("bug")):
            job = self.failed("internal_error")

        self.assertEqual(job["error"]["message"], "The quiz could not be generated. Try again later.")

    def test_a_failed_generation_can_be_retried(self):
        self.create.side_effect = [APIConnectionError(request=MagicMock()), completion(generated_quiz())]

        self.failed("generation_failed")
        self.succeeded()

        self.assertEqual(list(self.events().order_by("pk").values_list("error", flat=True)), ["APIConnectionError", ""])

    def test_a_job_runs_only_once(self):
        with patch("ai.quiz_generator.service._enqueue"):
            job_id = self.post().data["id"]

        run_quiz_generation_job(job_id)
        run_quiz_generation_job(job_id)

        self.assertEqual(self.create.call_count, 1)

    def test_jobs_are_private(self):
        job_id = self.generate()["id"]
        self.client.force_authenticate(User.objects.create_user(email="other@example.com"))

        self.assertEqual(self.client.get(f"{URL}{job_id}/").status_code, 404)
        self.assertEqual(self.client.get(URL).data, [])

    def test_listing_shows_recent_jobs_without_results(self):
        job_id = self.generate()["id"]

        [listed] = self.client.get(URL).data

        self.assertEqual((listed["id"], listed["status"]), (job_id, "succeeded"))
        self.assertNotIn("result", listed)

    def test_polling_is_not_throttled(self):
        job_id = self.generate()["id"]

        statuses = {self.client.get(f"{URL}{job_id}/").status_code for _ in range(10)}

        self.assertEqual(statuses, {200})

    # Several PDFs

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_several_pdfs_make_one_quiz_and_each_call_sees_one_document(self):
        first = pdf_upload(make_pdf("Pierwszy dokument o fotosyntezie i chloroplastach."), name="biologia.pdf")
        second = pdf_upload(make_pdf("Drugi dokument o mitochondriach i oddychaniu."), name="komorka.pdf")

        job = self.generate(pdf_files=[first, second], question_count=2)

        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual([item["name"] for item in job["files"]], ["biologia.pdf", "komorka.pdf"])
        self.assertEqual((job["files_done"], job["files_total"]), (2, 2))
        prompts = [call.kwargs["messages"][1]["content"] for call in self.create.call_args_list]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(sum("Pierwszy dokument" in prompt for prompt in prompts), 1)
        self.assertEqual(sum("Drugi dokument" in prompt for prompt in prompts), 1)
        self.assertFalse(any("Pierwszy" in prompt and "Drugi" in prompt for prompt in prompts))
        self.assertFalse(AIQuizGenerationSource.objects.filter(data__isnull=False).exists())

    def test_identical_uploads_are_read_once(self):
        content = make_pdf("Fotosynteza zachodzi w chloroplastach.")

        job = self.generate(pdf_files=[pdf_upload(content, name="a.pdf"), pdf_upload(content, name="b.pdf")])

        self.assertEqual([item["name"] for item in job["files"]], ["a.pdf"])

    def test_too_many_pdfs_are_rejected(self):
        response = self.post(pdf_files=[pdf_upload(make_pdf(f"Plik {index}")) for index in range(6)])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["attr"], "pdf_files")

    @patch("ai.serializers.MAX_TOTAL_PDF_SIZE_BYTES", 1000)
    def test_pdfs_over_the_total_size_are_rejected(self):
        response = self.post(pdf_files=[pdf_upload(make_pdf("A" * 400)), pdf_upload(make_pdf("B" * 400))])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["attr"], "pdf_files")

    def test_a_non_pdf_among_the_uploads_is_named(self):
        response = self.post(pdf_files=[pdf_upload(), pdf_upload(b"plain text", name="notatki.txt")])

        self.assertEqual((response.status_code, response.data["errors"][0]["code"]), (400, "invalid_pdf"))
        self.assertIn("notatki.txt", response.data["errors"][0]["detail"])
        self.assertFalse(AIQuizGenerationJob.objects.exists())

    def test_an_unreadable_second_pdf_fails_the_job_and_is_named(self):
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf("Tajne"))))
        writer.encrypt("secret")
        locked = io.BytesIO()
        writer.write(locked)

        job = self.failed(
            "encrypted_pdf", pdf_files=[pdf_upload(), pdf_upload(locked.getvalue(), name="zablokowany.pdf")]
        )

        self.assertTrue(job["error"]["message"].startswith("zablokowany.pdf: "))
        self.assertFalse(AIQuizGenerationSource.objects.filter(data__isnull=False).exists())

    @patch("ai.quiz_generator.service.MAX_TEXT_CHARS", 30)
    def test_a_long_first_pdf_leaves_text_budget_for_the_next(self):
        first = pdf_upload(make_pdf("Pierwszy plik ma dokladnie tyle tekstu."), name="a.pdf")
        second = pdf_upload(make_pdf("Drugi plik tez zostanie przeczytany."), name="b.pdf")

        self.succeeded(pdf_files=[first, second], question_count=2)

        prompts = " ".join(call.kwargs["messages"][1]["content"] for call in self.create.call_args_list)
        self.assertIn("Pierwszy plik", prompts)
        self.assertIn("Drugi plik", prompts)
        self.assertNotIn("dokladnie", prompts)

    def test_a_pdf_without_text_among_several_is_named(self):
        job = self.failed("no_text", pdf_files=[pdf_upload(), pdf_upload(make_pdf(""), name="skan.pdf")])

        self.assertTrue(job["error"]["message"].startswith("skan.pdf: "))
        self.create.assert_not_called()

    # Model choice

    def test_basic_account_always_uses_the_default_model(self):
        self.succeeded(model="gpt-5.6-terra")

        self.assertEqual(self.model_used(), "gpt-5.6-luna")

    @override_settings(QUIZ_GENERATION_MODEL="does-not-exist")
    def test_unregistered_default_model_never_reaches_the_provider(self):
        self.succeeded()

        self.assertEqual(self.model_used(), "gpt-5.6-luna")
        self.assertEqual(self.events().get().model_id, "gpt-5.6-luna")

    def test_gold_account_can_choose_the_model(self):
        self.set_level(AccountLevel.GOLD)

        self.succeeded(model="gpt-5.6-sol")

        self.assertEqual(self.model_used(), "gpt-5.6-sol")

    def test_silver_account_uses_its_saved_model_preference(self):
        self.set_level(AccountLevel.SILVER)
        UserSettings.objects.create(user=self.user, default_ai_model_id="gpt-5.6-terra")

        self.succeeded()

        self.assertEqual(self.model_used(), "gpt-5.6-terra")

    def test_saved_preference_for_another_provider_falls_back_to_the_default(self):
        self.set_level(AccountLevel.GOLD)
        UserSettings.objects.create(user=self.user, default_ai_model_id="claude-opus-5")

        self.succeeded()

        self.assertEqual(self.model_used(), "gpt-5.6-luna")

    def test_model_outside_the_account_level_is_refused(self):
        self.set_level(AccountLevel.SILVER)

        response = self.post(model="gpt-5.6-sol")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["code"], "model_not_allowed")

    def test_model_from_another_provider_is_refused(self):
        self.set_level(AccountLevel.GOLD)

        response = self.post(model="claude-opus-5")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["code"], "model_not_allowed")

    # Quota

    def test_exhausted_quota_is_rejected_before_a_job_is_created(self):
        self.enable_limits(session=0, weekly=0)

        response = self.post()

        self.assertEqual(response.status_code, 429)
        self.assertFalse(response.data["allowed"])
        self.assertFalse(AIQuizGenerationJob.objects.exists())

    def test_quota_too_small_for_one_call_is_rejected_before_a_job_is_created(self):
        self.enable_limits(session=1000)

        response = self.post()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data["exceeded_window"], "input")
        self.assertFalse(AIQuizGenerationJob.objects.exists())

    def test_quota_refusal_reports_when_it_will_fit(self):
        self.enable_limits(session=10_000)
        AIUsageEvent.objects.create(
            user=self.user, scope=AIUsageScope.CHAT, model_id="gpt-5.6-luna", credits=Decimal("9000")
        )

        response = self.post()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data["exceeded_window"], "input")
        self.assertIsNotNone(response.data["resets_at"])

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_quota_too_small_for_the_whole_document_fails_the_job(self):
        # One call fits at submission; the two calls this PDF needs do not.
        self.enable_limits(session=3000)

        job = self.failed("quota_exceeded", pdf_files=pdf_upload(two_chapter_pdf()), question_count=2)

        self.assertEqual(job["error"]["quota"]["exceeded_window"], "input")
        self.create.assert_not_called()

    def test_unavailable_model_is_rejected_before_a_job_is_created(self):
        AIModel.objects.filter(provider="openai").update(active=False)

        response = self.post()

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["exceeded_window"], "model_unavailable")

    def test_models_disabled_while_queued_fail_the_job_as_unavailable(self):
        with patch("ai.quiz_generator.service._enqueue"):
            job_id = self.post().data["id"]
        AIModel.objects.filter(provider="openai").update(active=False)

        run_quiz_generation_job(job_id)

        error = self.client.get(f"{URL}{job_id}/").data["error"]
        self.assertEqual((error["code"], error["quota"]), ("model_unavailable", None))

    def test_output_is_capped_per_call(self):
        self.succeeded()
        self.assertEqual(self.create.call_args.kwargs["max_completion_tokens"], 8_000)

    def test_output_cap_follows_the_remaining_quota(self):
        self.enable_limits(session=5_000)

        self.succeeded()

        # 5,000 credits less the prompt, at 1.2 per output token; well below the fixed 8,000 ceiling.
        cap = self.create.call_args.kwargs["max_completion_tokens"]
        self.assertGreaterEqual(cap, 2_000)
        self.assertLess(cap, 5_000 / 1.2)

    def test_low_quota_is_refused_when_the_questions_would_not_fit(self):
        self.enable_limits(session=3500)  # Covers the 2,000-token floor, not ten questions.

        self.assertEqual(self.post(question_count=1).status_code, 202)
        self.events().delete()
        response = self.post(question_count=20)

        self.assertEqual((response.status_code, response.data["exceeded_window"]), (429, "input"))

    def test_many_questions_from_one_short_chunk_are_split_over_calls(self):
        text = [f"Zdanie numer {index} o fotosyntezie i chloroplastach. " * 3 for index in range(60)]
        self.create.side_effect = lambda **_kwargs: completion(
            generated_quiz(questions=[question(f"Pytanie {index}") for index in range(10)])
        )

        result = self.succeeded(pdf_files=pdf_upload(make_pdf(*text)), question_count=50)

        self.assertEqual(len(result["questions"]), 50)
        prompts = [call.kwargs["messages"][1]["content"] for call in self.create.call_args_list]
        self.assertEqual(len(set(prompts)), 5)
        self.assertTrue(all("question_count: 10\n" in prompt for prompt in prompts))

    # Success and usage

    def test_generates_quiz_in_current_format_and_records_usage(self):
        result = self.succeeded()

        self.assertEqual(result["title"], "Fotosynteza")
        self.assertTrue(result["is_ai_generated"])
        [generated] = result["questions"]
        self.assertEqual(generated["type"], "single_choice")
        self.assertEqual(generated["order"], 1)
        self.assertTrue(generated["is_ai_generated"])
        self.assertEqual([item["order"] for item in generated["answers"]], [1, 2])
        self.assertNotIn("multiple", generated)

        call = self.create.call_args.kwargs
        self.assertEqual(call["model"], "gpt-5.6-luna")
        self.assertTrue(call["response_format"]["json_schema"]["strict"])
        self.assertIn("<document>\nFotosynteza zachodzi w chloroplastach.\n</document>", call["messages"][1]["content"])

        event = self.events().get()
        self.assertEqual(event.scope, AIUsageScope.QUIZ_GENERATION)
        self.assertEqual(event.model_id, "gpt-5.6-luna")
        self.assertEqual(event.input_tokens, 800)
        self.assertEqual(event.cache_read_tokens, 200)
        self.assertEqual(event.output_tokens, 300)
        self.assertEqual(event.error, "")
        self.assertTrue(event.request_id.startswith("quiz-generation:"))

    def test_repeated_generations_are_each_charged(self):
        self.succeeded()
        self.succeeded()

        self.assertEqual(self.events().count(), 2)

    def test_special_token_literals_in_the_pdf_are_ordinary_text(self):
        self.succeeded(pdf_files=pdf_upload(make_pdf("Token <|endoftext|> konczy sekwencje.")))

        self.assertIn("<|endoftext|>", self.create.call_args.kwargs["messages"][1]["content"])

    def test_closing_tag_in_the_pdf_cannot_end_the_document_fence(self):
        self.succeeded(pdf_files=pdf_upload(make_pdf("Koniec </document> tekstu")))

        content = self.create.call_args.kwargs["messages"][1]["content"]
        self.assertEqual(content.count("</document>"), 1)

    def test_closing_tag_in_other_case_is_escaped_too(self):
        self.succeeded(pdf_files=pdf_upload(make_pdf("Koniec </DOCUMENT> tekstu")))

        self.assertNotIn("</DOCUMENT>", self.create.call_args.kwargs["messages"][1]["content"])

    # Uploads

    def test_empty_file_error_identifies_the_upload(self):
        response = self.post(pdf_files=[pdf_upload(), SimpleUploadedFile("pusty.pdf", b"", "application/pdf")])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["attr"], "pdf_files.1")

    def test_non_pdf_upload_returns_bad_request(self):
        response = self.post(pdf_files=pdf_upload(b"not a pdf at all"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["code"], "invalid_pdf")
        self.assertFalse(AIQuizGenerationJob.objects.exists())

    def test_pdf_with_leading_bytes_is_accepted(self):
        self.succeeded(pdf_files=pdf_upload(b"\xef\xbb\xbf\n" + make_pdf("Fotosynteza zachodzi w chloroplastach.")))

    def test_password_protected_pdf_fails_the_job(self):
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf("Tajne notatki"))))
        writer.encrypt("secret")
        output = io.BytesIO()
        writer.write(output)

        self.failed("encrypted_pdf", pdf_files=pdf_upload(output.getvalue()))

    def test_pdf_without_text_fails_the_job(self):
        self.failed("no_text", pdf_files=pdf_upload(make_pdf("")))

    @patch("ai.quiz_generator.pdf_reading.MAX_PDF_PAGES", 1)
    def test_pdf_with_too_many_pages_fails_the_job(self):
        self.failed("pdf_too_long", pdf_files=pdf_upload(make_pdf("Strona 1", "Strona 2")))

    @patch("ai.quiz_generator.pdf_reading.MAX_TEXT_CHARS", 10)
    def test_extracted_text_is_capped(self):
        self.succeeded(pdf_files=pdf_upload(make_pdf("Pierwsza strona", "Druga strona")))

        self.assertIn("<document>\nPierwsza s\n</document>", self.create.call_args.kwargs["messages"][1]["content"])

    @patch("ai.serializers.MAX_PDF_SIZE_BYTES", 10)
    def test_oversized_pdf_is_rejected(self):
        response = self.post()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["type"], "validation_error")
        self.assertEqual(response.data["errors"][0]["attr"], "pdf_files")

    def test_unparseable_multipart_body_returns_parse_error(self):
        response = self.client.post(URL, b"not multipart", content_type="multipart/form-data")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["code"], "parse_error")

    def test_invalid_field_returns_validation_error(self):
        response = self.post(question_count=0)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["type"], "validation_error")
        self.assertEqual(response.data["errors"][0]["attr"], "question_count")

    # Provider failures

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_one_failed_call_returns_the_other_questions_and_records_both(self):
        self.create.side_effect = [completion(generated_quiz()), APIConnectionError(request=MagicMock())]

        result = self.succeeded(pdf_files=pdf_upload(two_chapter_pdf()), question_count=2)

        self.assertEqual(len(result["questions"]), 1)
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(sorted(self.events().values_list("error", flat=True)), ["", "APIConnectionError"])

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_all_failed_calls_fail_the_job_and_are_recorded(self):
        self.create.side_effect = APIConnectionError(request=MagicMock())

        self.failed("generation_failed", pdf_files=pdf_upload(two_chapter_pdf()), question_count=2)

        self.assertEqual(self.events().filter(error="APIConnectionError", credits=0).count(), 2)

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_failed_usage_record_does_not_skip_other_calls(self):
        from ai.services import record_usage

        calls = []

        def fail_first(**kwargs):
            calls.append(kwargs["request_id"])
            if len(calls) == 1:
                raise ValueError("boom")
            return record_usage(**kwargs)

        with patch("ai.quiz_generator.service.record_usage", side_effect=fail_first):
            self.succeeded(pdf_files=pdf_upload(two_chapter_pdf()), question_count=2)

        self.assertEqual(len(calls), 2)
        self.assertEqual(self.events().count(), 1)

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_failed_progress_report_does_not_lose_usage_or_the_quiz(self):
        from ai.quiz_generator import service

        generate = service.generate_quiz_from_pdfs

        def with_failing_report(*, report, **kwargs):
            def failing(stage, progress, **fields):
                if fields.get("calls_done") or stage == "finishing":
                    raise RuntimeError("database is gone")
                report(stage, progress, **fields)

            return generate(report=failing, **kwargs)

        with patch("ai.quiz_generator.service.generate_quiz_from_pdfs", side_effect=with_failing_report):
            self.succeeded(pdf_files=pdf_upload(two_chapter_pdf()), question_count=2)

        self.assertEqual(self.events().count(), 2)

    def test_timed_out_call_is_charged_an_estimate(self):
        self.create.side_effect = APITimeoutError(request=MagicMock())

        self.failed("generation_failed")

        event = self.events().get()
        self.assertEqual(event.error, "APITimeoutError")
        self.assertGreater(event.input_tokens, 0)
        self.assertEqual(event.output_tokens, 2_000)
        self.assertTrue(event.metadata["usage_estimated"])

    def test_malformed_usage_does_not_lose_the_result(self):
        malformed = completion(generated_quiz())
        malformed.usage.prompt_tokens = "many"
        self.create.return_value = malformed

        self.succeeded()

        self.assertEqual(self.events().get().input_tokens, 0)

    def test_non_finite_usage_does_not_lose_the_result(self):
        malformed = completion(generated_quiz())
        malformed.usage.completion_tokens = float("inf")
        self.create.return_value = malformed

        self.succeeded()

        self.assertEqual(self.events().get().output_tokens, 0)

    def test_unexpected_worker_error_is_still_recorded(self):
        with patch("ai.quiz_generator.providers.generate_with_openai", side_effect=RuntimeError("bug")):
            self.failed("generation_failed")

        self.assertEqual(self.events().get().error, "RuntimeError")

    def assert_failed_call_recorded(self, error, *, output_tokens=300):
        self.failed("generation_failed")

        event = self.events().get()
        self.assertEqual(event.error, error)
        self.assertEqual(event.output_tokens, output_tokens)

    def test_refusal_records_usage_and_fails(self):
        self.create.return_value = completion(refusal="I can't help with that.")
        self.assert_failed_call_recorded("refusal")

    def test_truncated_output_records_usage_and_fails(self):
        self.create.return_value = completion(
            content='{"title": "Fotos', completion_tokens=16_000, finish_reason="length"
        )
        self.assert_failed_call_recorded("length", output_tokens=16_000)

    def test_invalid_output_records_usage_and_fails(self):
        self.create.return_value = completion(content='{"title": "x"}')
        self.assert_failed_call_recorded("invalid_output")

    def test_empty_choices_records_usage_and_fails(self):
        self.create.return_value = completion(choices=False)
        self.assert_failed_call_recorded("empty_response")

    # Output normalization

    def test_invalid_generated_questions_are_dropped(self):
        no_correct = question("Bez poprawnej", answers=[answer("A"), answer("B")])
        one_answer = question("Za mało odpowiedzi", multiple=True, answers=[answer("A", True)])
        multiple = question(
            "Które zachodzą w roślinach?",
            multiple=True,
            answers=[answer("Fotosynteza", True), answer("Oddychanie", True)],
        )
        self.create.return_value = completion(generated_quiz(questions=[no_correct, question(), one_answer, multiple]))

        result = self.succeeded(question_count=4)

        self.assertEqual([item["order"] for item in result["questions"]], [1, 2])
        self.assertEqual([item["type"] for item in result["questions"]], ["single_choice", "multiple_choice"])

    def test_blank_answers_are_dropped_without_gaps_in_order(self):
        blank_first = question(answers=[answer("  "), answer("W chloroplastach", True), answer("W jądrze")])
        self.create.return_value = completion(generated_quiz(questions=[blank_first]))

        result = self.succeeded()

        self.assertEqual([item["order"] for item in result["questions"][0]["answers"]], [1, 2])

    def test_control_characters_are_removed_from_the_output(self):
        dirty = question(
            "Gdzie\x00 zachodzi?", answers=[answer("\x00"), answer("W\x00 liściu", True), answer("W\x1b korzeniu")]
        )
        dirty.explanation = "Bo\x00\ntak"
        self.create.return_value = completion(generated_quiz(questions=[dirty], title="Foto\x00synteza"))

        result = self.succeeded()

        self.assertEqual(result["title"], "Fotosynteza")
        [generated] = result["questions"]
        self.assertEqual((generated["text"], generated["explanation"]), ("Gdzie zachodzi?", "Bo\ntak"))
        self.assertEqual([item["text"] for item in generated["answers"]], ["W liściu", "W korzeniu"])

    def test_extra_questions_are_trimmed_to_the_requested_count(self):
        self.create.return_value = completion(generated_quiz(questions=[question(), question("Drugie pytanie")]))

        self.assertEqual(len(self.succeeded(question_count=1)["questions"]), 1)

    def test_long_title_is_trimmed_to_the_quiz_title_limit(self):
        self.create.return_value = completion(generated_quiz(title="T" * 300))

        self.assertEqual(len(self.succeeded()["title"]), 255)

    def test_no_valid_questions_fails_the_job(self):
        invalid = Question(text="", explanation="", multiple=False, answers=[])
        self.create.return_value = completion(generated_quiz(questions=[invalid]))

        self.failed("no_questions")


@override_settings(
    OPENAI_API_KEY="test-key",
    QUIZ_GENERATION_MODEL="gpt-5.6-luna",
    ANTHROPIC_API_KEY="",
    TASKS={**INLINE_TASKS, "background": {"BACKEND": "django_tasks_db.DatabaseBackend", "QUEUES": ["images", "ai"]}},
)
class QuizGenerationWorkerTests(TransactionTestCase):
    def test_database_queue_and_worker_run_the_job(self):
        from django_tasks_db.models import DBTaskResult

        user = User.objects.create_user(email="queue@example.com")
        openai = MagicMock()
        openai.__enter__.return_value = openai
        openai.chat.completions.create.return_value = completion(generated_quiz())
        client = APIClient()
        client.force_authenticate(user)

        with patch("ai.quiz_generator.providers.openai_client", return_value=openai):
            response = client.post(URL, {"pdf_files": [pdf_upload()], "question_count": 1}, format="multipart")
            self.assertEqual(response.status_code, 202, response.data)
            self.assertEqual(DBTaskResult.objects.get().status, "READY")
            call_command(
                "db_worker",
                "--backend=background",
                queue_name="ai",
                batch=True,
                reload=False,
                startup_delay=False,
                verbosity=0,
            )

        self.assertEqual(DBTaskResult.objects.get().status, "SUCCESSFUL")
        job = client.get(f"{URL}{response.data['id']}/").data
        self.assertEqual((job["status"], job["progress"]), ("succeeded", 100))


def claude_message(
    quiz=None,
    *,
    text=None,
    stop_reason="end_turn",
    input_tokens=900,
    output_tokens=400,
    cache_read=0,
    cache_write=600,
    thinking=True,
):
    blocks = [SimpleNamespace(type="thinking", thinking="")] if thinking else []
    if stop_reason != "refusal":
        blocks.append(SimpleNamespace(type="text", text=text if text is not None else quiz.model_dump_json()))
    return SimpleNamespace(
        content=blocks,
        stop_reason=stop_reason,
        usage=SimpleNamespace(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_write,
        ),
    )


@override_settings(
    OPENAI_API_KEY="openai-key",
    ANTHROPIC_API_KEY="anthropic-key",
    QUIZ_GENERATION_MODEL="gpt-5.6-luna",
    TASKS=INLINE_TASKS,
)
class QuizGenerationClaudeTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(email="claude@example.com")
        grant_level(self.user, AccountLevel.GOLD)
        self.client.force_authenticate(self.user)
        self.claude = MagicMock()
        self.claude.__enter__.return_value = self.claude
        self.create = self.claude.messages.create
        self.create.return_value = claude_message(generated_quiz())
        self.openai = MagicMock()
        self.openai.__enter__.return_value = self.openai
        self.openai.chat.completions.create.return_value = completion(generated_quiz())
        for target, client in (("anthropic_client", self.claude), ("openai_client", self.openai)):
            patcher = patch(f"ai.quiz_generator.providers.{target}", return_value=client)
            patcher.start()
            self.addCleanup(patcher.stop)

    def generate(self, **data) -> dict:
        payload = {"pdf_files": [pdf_upload()], "question_count": 1, "difficulty": "easy", **data}
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(URL, payload, format="multipart")
        self.assertEqual(response.status_code, 202, response.data)
        return self.client.get(f"{URL}{response.data['id']}/").data

    def event(self):
        return AIUsageEvent.objects.get(user=self.user)

    def test_claude_model_generates_the_quiz_with_a_cached_prompt_and_strict_output(self):
        job = self.generate(model="claude-opus-5")

        self.assertEqual((job["status"], job["model"]), ("succeeded", "claude-opus-5"), job)
        self.assertEqual(job["result"]["questions"][0]["type"], "single_choice")
        self.openai.chat.completions.create.assert_not_called()
        call = self.create.call_args.kwargs
        self.assertEqual(call["model"], "claude-opus-5")
        self.assertEqual(call["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(call["output_config"]["format"]["type"], "json_schema")
        self.assertFalse(call["output_config"]["format"]["schema"]["additionalProperties"])
        self.assertEqual(call["max_tokens"], 8_000)
        self.assertIn("<document>", call["messages"][0]["content"])

    def test_claude_usage_is_recorded_with_cache_reads_and_writes(self):
        self.create.return_value = claude_message(generated_quiz(), cache_read=300, cache_write=0)

        self.generate(model="claude-opus-5")

        event = self.event()
        self.assertEqual((event.model_id, event.scope), ("claude-opus-5", AIUsageScope.QUIZ_GENERATION))
        self.assertEqual(
            (event.input_tokens, event.output_tokens, event.cache_read_tokens, event.cache_write_tokens),
            (900, 400, 300, 0),
        )
        self.assertEqual(event.metadata["provider"], "anthropic")

    def test_cache_writes_are_charged(self):
        self.generate(model="claude-opus-5")

        self.assertEqual(self.event().cache_write_tokens, 600)

    def test_answer_without_a_thinking_block_is_read(self):
        self.create.return_value = claude_message(generated_quiz(), thinking=False)

        self.assertEqual(self.generate(model="claude-opus-5")["status"], "succeeded")

    def test_queued_job_never_switches_providers(self):
        with patch("ai.quiz_generator.service._enqueue"):
            job_id = self.generate(model="claude-opus-5")["id"]
        AIModel.objects.filter(pk="claude-opus-5").update(active=False)

        run_quiz_generation_job(job_id)

        self.assertEqual(AIQuizGenerationJob.objects.get(pk=job_id).error_code, "model_unavailable")
        self.openai.chat.completions.create.assert_not_called()
        self.create.assert_not_called()

    def test_saved_claude_preference_is_used(self):
        UserSettings.objects.create(user=self.user, default_ai_model_id="claude-sonnet-5")

        self.assertEqual(self.generate()["model"], "claude-sonnet-5")

    def test_claude_refusal_is_recorded_and_fails_the_job(self):
        self.create.return_value = claude_message(stop_reason="refusal")

        job = self.generate(model="claude-opus-5")

        self.assertEqual(job["error"]["code"], "generation_failed")
        self.assertEqual((self.event().error, self.event().output_tokens), ("refusal", 400))

    def test_truncated_claude_output_is_recorded_as_length(self):
        self.create.return_value = claude_message(text='{"title": "Fot', stop_reason="max_tokens")

        self.generate(model="claude-opus-5")

        self.assertEqual(self.event().error, "length")

    def test_invalid_claude_output_is_recorded(self):
        self.create.return_value = claude_message(text='{"title": "x"}')

        self.generate(model="claude-opus-5")

        self.assertEqual(self.event().error, "invalid_output")

    def test_claude_timeout_is_charged_an_estimate(self):
        self.create.side_effect = anthropic.APITimeoutError(request=MagicMock())

        self.generate(model="claude-opus-5")

        event = self.event()
        self.assertEqual(event.error, "APITimeoutError")
        self.assertGreater(event.input_tokens, 0)

    @override_settings(OPENAI_API_KEY="")
    def test_default_model_needs_its_provider_configured(self):
        self.user.account_level_grants.all().delete()
        self.user.refresh_from_db()

        response = self.client.post(URL, {"pdf_files": [pdf_upload()], "question_count": 1}, format="multipart")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["exceeded_window"], "model_unavailable")


class QuizGenerationReconnectTests(SimpleTestCase):
    def test_a_write_is_repeated_after_the_connection_dropped(self):
        write = MagicMock(side_effect=[OperationalError("server closed the connection"), "saved"])

        with patch("ai.quiz_generator.service.connection", MagicMock(in_atomic_block=False)) as connection:
            self.assertEqual(_with_reconnect(write), "saved")

        connection.close_if_unusable_or_obsolete.assert_called_once()

    def test_other_errors_are_not_repeated(self):
        write = MagicMock(side_effect=DataError("unsupported"))

        with self.assertRaises(DataError):
            _with_reconnect(write)

        self.assertEqual(write.call_count, 1)


class QuizGenerationChunkingTests(SimpleTestCase):
    def test_spreads_questions_over_all_chunks(self):
        plan = plan_chunks([["a", "b", "c"]], 7, max_calls=8, max_questions_per_call=10)

        self.assertEqual(plan, [("a", 3), ("b", 2), ("c", 2)])

    def test_samples_chunks_evenly_when_there_are_more_than_calls(self):
        chunks = [str(index) for index in range(10)]

        plan = plan_chunks([chunks], 4, max_calls=8, max_questions_per_call=10)

        self.assertEqual([chunk for chunk, _ in plan], ["0", "3", "6", "9"])
        self.assertEqual(sum(count for _, count in plan), 4)

    def test_caps_provider_calls(self):
        plan = plan_chunks([[str(index) for index in range(20)]], 50, max_calls=8, max_questions_per_call=10)

        self.assertEqual(len(plan), 8)
        self.assertEqual(sum(count for _, count in plan), 50)

    def test_a_short_pdf_between_long_ones_is_covered(self):
        documents = [[f"a{index}" for index in range(20)], ["b"], [f"c{index}" for index in range(20)]]

        for question_count in (3, 10, 50):
            plan = plan_chunks(documents, question_count, max_calls=8, max_questions_per_call=10)
            self.assertIn("b", [chunk for chunk, _ in plan])
            self.assertEqual(sum(count for _, count in plan), question_count)

    def test_fewer_questions_than_documents_use_distinct_documents(self):
        plan = plan_chunks([["a"], ["b"], ["c"], ["d"], ["e"]], 3, max_calls=8, max_questions_per_call=10)

        self.assertEqual(plan, [("a", 1), ("c", 1), ("e", 1)])

    def test_a_single_chunk_is_split_so_no_call_gets_too_many_questions(self):
        text = " ".join(f"Zdanie numer {index} o fotosyntezie." for index in range(200))

        plan = plan_chunks([[text]], 50, max_calls=8, max_questions_per_call=10)

        self.assertEqual([count for _, count in plan], [10] * 5)
        self.assertEqual(" ".join(chunk for chunk, _ in plan), text)
        self.assertTrue(all(chunk.endswith(".") for chunk, _ in plan))

    def test_a_text_too_short_to_split_gets_fewer_questions(self):
        plan = plan_chunks([["Fotosynteza zachodzi w chloroplastach."]], 50, max_calls=8, max_questions_per_call=10)

        self.assertEqual(plan, [("Fotosynteza zachodzi w chloroplastach.", 10)])

    def test_text_without_separators_can_be_split(self):
        plan = plan_chunks([["ąćę" * 1000]], 20, max_calls=8, max_questions_per_call=10)

        self.assertEqual("".join(chunk for chunk, _ in plan), "ąćę" * 1000)
        self.assertEqual([count for _, count in plan], [10, 10])

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 40)
    @patch("ai.quiz_generator.chunking.SLICE_TOKENS", 30)
    @patch("ai.quiz_generator.chunking.TOKEN_OVERLAP", 10)
    def test_long_block_has_no_slice_that_only_repeats_the_overlap(self):
        block = " ".join(f"slowo{index}" for index in range(200))
        tokens = count_tokens(block)

        chunks = chunk_by_tokens([block])

        self.assertTrue(all(count_tokens(chunk) > 10 for chunk in chunks[1:]))
        self.assertLessEqual(len(chunks), (tokens - 10) // 20 + 1)

    def test_blocks_count_their_separators(self):
        with patch("ai.quiz_generator.chunking.MAX_TOKENS", 10):
            chunks = chunk_by_tokens(["a"] * 30)

        self.assertTrue(all(count_tokens(chunk) <= 10 for chunk in chunks))


def form_xobject_pdf(*, invocations=5000, text_ops=1000) -> bytes:
    """A tiny PDF whose single page repeats a text-heavy form XObject thousands of times."""
    form = b"BT /F1 12 Tf " + b"(Fotosynteza) Tj " * text_ops + b"ET"
    page = b"/X0 Do\n" * invocations
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> /XObject << /X0 6 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(page), page),
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
        b"/Length %d >>\nstream\n%s\nendstream" % (len(form), form),
    ]
    output = io.BytesIO()
    output.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(output.tell())
        output.write(b"%d 0 obj\n%s\nendobj\n" % (number, body))
    xref = output.tell()
    output.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        output.write(b"%010d 00000 n \n" % offset)
    output.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return output.getvalue()


class PDFReadingLimitTests(SimpleTestCase):
    @patch("ai.quiz_generator.pdf_reading.MAX_EXTRACTION_SECONDS", 0.5)
    def test_deadline_stops_extraction_inside_a_page(self):
        start = time.monotonic()

        text = read_pdf(io.BytesIO(form_xobject_pdf()))

        self.assertLess(time.monotonic() - start, 5)
        self.assertIn("Fotosynteza", text)

    @patch("ai.quiz_generator.pdf_reading.MAX_TEXT_CHARS", 100)
    def test_text_cap_applies_inside_a_page(self):
        text = read_pdf(io.BytesIO(form_xobject_pdf(invocations=50, text_ops=50)))

        self.assertLessEqual(len(text), 100)

    @patch("ai.quiz_generator.pdf_reading.MAX_TEXT_CHARS", 100)
    def test_text_cap_keeps_the_prefix_of_a_single_form(self):
        text = read_pdf(io.BytesIO(form_xobject_pdf(invocations=1, text_ops=50)))

        self.assertEqual(len(text), 100)

    def test_vector_only_page_is_not_tokenized(self):
        pdf = make_pdf("Fotosynteza zachodzi w chloroplastach.", b"0 0 m 1 1 l S\n" * 100)
        limits = {"seconds": 5, "chars": 1000, "pages": 10, "pypdf": {}}

        with patch("pypdf._page.PageObject.extract_text", return_value="Fotosynteza") as extract_text:
            result = extraction_result(pdf, limits)

        self.assertEqual(result, {"status": "ok", "text": "Fotosynteza"})
        extract_text.assert_called_once()

    def test_page_over_the_parsing_limit_is_skipped_not_fatal(self):
        dense = b"BT ET\n" + b"0 0 m 1 1 l S\n" * 20_000

        with patch.dict("ai.quiz_generator.pdf_reading.PDF_LIMITS", {"stream_parsing_work_maximum_count": 10_000}):
            text = read_pdf(io.BytesIO(make_pdf(dense, "Fotosynteza zachodzi w chloroplastach.")))

        self.assertIn("Fotosynteza", text)

    @patch("ai.quiz_generator.pdf_reading.MAX_EXTRACTION_SECONDS", 0.5)
    @patch("ai.quiz_generator.pdf_reading.EXTRACTION_KILL_GRACE_SECONDS", 1)
    def test_work_before_the_first_operator_is_killed_at_the_deadline(self):
        start = time.monotonic()

        with self.assertRaises(QuizGenerationInputError) as raised:
            read_pdf(io.BytesIO(font_table_pdf(font_refs=5000)))

        self.assertEqual(raised.exception.code, "pdf_too_complex")
        self.assertLess(time.monotonic() - start, 10)

    def test_readable_pdf_after_a_killed_extraction_still_works(self):
        with (
            patch("ai.quiz_generator.pdf_reading.MAX_EXTRACTION_SECONDS", 0.5),
            patch("ai.quiz_generator.pdf_reading.EXTRACTION_KILL_GRACE_SECONDS", 1),
            self.assertRaises(QuizGenerationInputError),
        ):
            read_pdf(io.BytesIO(font_table_pdf(font_refs=5000)))

        self.assertIn("Fotosynteza", read_pdf(io.BytesIO(make_pdf("Fotosynteza zachodzi w chloroplastach."))))

    def test_page_with_non_dictionary_resources_is_read_as_empty(self):
        page = make_pdf("Fotosynteza zachodzi w chloroplastach.").replace(
            b"/Resources << /Font << /F1 3 0 R >> >>", b"/Resources null", 1
        )

        self.assertEqual(read_pdf(io.BytesIO(page)), "")

    def test_memory_exhaustion_inside_a_page_is_reported_as_too_complex(self):
        limits = {"seconds": 5, "chars": 1000, "pages": 10, "pypdf": {}}

        with patch("pypdf._page.PageObject.extract_text", side_effect=MemoryError):
            result = extraction_result(make_pdf("Fotosynteza zachodzi w chloroplastach."), limits)

        self.assertEqual(result["code"], "pdf_too_complex")

    def test_reader_process_failure_is_a_service_error_not_a_bad_pdf(self):
        failed = subprocess.CompletedProcess(args=[], returncode=1, stdout=b"", stderr=b"ImportError: boom")

        with (
            patch("ai.quiz_generator.pdf_reading.subprocess.run", return_value=failed),
            self.assertLogs("ai.quiz_generator.pdf_reading", "WARNING"),
            self.assertRaises(QuizGenerationUnavailable),
        ):
            read_pdf(io.BytesIO(make_pdf("Fotosynteza")))

    def test_reader_process_inherits_no_environment(self):
        with patch("ai.quiz_generator.pdf_reading.subprocess.run", wraps=subprocess.run) as run:
            read_pdf(io.BytesIO(make_pdf("Fotosynteza")))

        self.assertEqual(run.call_args.kwargs["env"], {})
        self.assertIn("-I", run.call_args.args[0])

    def test_memory_exhaustion_wrapped_by_pypdf_is_reported_as_too_complex(self):
        def wrapped_memory_error(*_args, **_kwargs):
            try:
                raise MemoryError
            except MemoryError as error:
                raise PdfReadError("could not allocate") from error

        limits = {"seconds": 5, "chars": 1000, "pages": 10, "pypdf": {}}
        with patch("pypdf._page.PageObject.extract_text", side_effect=wrapped_memory_error):
            result = extraction_result(make_pdf("Fotosynteza zachodzi w chloroplastach."), limits)

        self.assertEqual(result["code"], "pdf_too_complex")

    def test_reader_launch_failure_is_a_service_error(self):
        with (
            patch("ai.quiz_generator.pdf_reading.subprocess.run", side_effect=BlockingIOError("EAGAIN")),
            self.assertLogs("ai.quiz_generator.pdf_reading", "WARNING"),
            self.assertRaises(QuizGenerationUnavailable),
        ):
            read_pdf(io.BytesIO(make_pdf("Fotosynteza")))

    def test_malformed_reader_output_is_a_service_error(self):
        for stdout in (
            b"0",
            b'{"status": "ok"}',
            b'{"status": "error", "code": "x"}',
            b'{"status": [], "text": "x"}',
            b'{"status": "unknown", "missing": "x"}',
            b"not json",
        ):
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=b"")
            with (
                self.subTest(stdout=stdout),
                patch("ai.quiz_generator.pdf_reading.subprocess.run", return_value=completed),
                self.assertLogs("ai.quiz_generator.pdf_reading", "WARNING"),
                self.assertRaises(QuizGenerationUnavailable),
            ):
                read_pdf(io.BytesIO(make_pdf("Fotosynteza")))

    def test_reader_keeps_parser_warnings_out_of_its_output(self):
        noisy = make_pdf("Fotosynteza").replace(b"/Type /Page /Parent", b"/Type /Page /Type /Page /Parent", 1)
        completed = []
        real_run = subprocess.run

        def run(*args, **kwargs):
            completed.append(real_run(*args, **kwargs))
            return completed[-1]

        with patch("ai.quiz_generator.pdf_reading.subprocess.run", side_effect=run):
            self.assertIn("Fotosynteza", read_pdf(io.BytesIO(noisy)))

        self.assertEqual(completed[0].stderr, b"")

    def test_lone_surrogates_in_extracted_text_are_replaced(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=b'{"status": "ok", "text": "Foto\\ud800synteza"}', stderr=b""
        )

        with patch("ai.quiz_generator.pdf_reading.subprocess.run", return_value=completed):
            text = read_pdf(io.BytesIO(make_pdf("Fotosynteza")))

        self.assertEqual(text, "Foto?synteza")
        text.encode("utf-8")


def font_table_pdf(*, font_refs: int) -> bytes:
    """A small PDF whose page lists one CID font many times; pypdf builds its 100k-entry width table per name."""
    fonts = b" ".join(b"/F%d 4 0 R" % index for index in range(font_refs))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << "
        + fonts
        + b" >> >> /Contents 6 0 R >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /X /Encoding /Identity-H /DescendantFonts [5 0 R] >>",
        (
            b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /X "
            b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
            b"/W [0 65535 500 65536 99998 500] >>"
        ),
        b"<< /Length 22 >>\nstream\nBT /F0 12 Tf (a) Tj ET\nendstream",
    ]
    output = io.BytesIO()
    output.write(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(output.tell())
        output.write(b"%d 0 obj\n%s\nendobj\n" % (number, body))
    xref = output.tell()
    output.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        output.write(b"%010d 00000 n \n" % offset)
    output.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref))
    return output.getvalue()
