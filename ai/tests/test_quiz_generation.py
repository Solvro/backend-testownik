import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from openai import APIConnectionError, LengthFinishReasonError
from pypdf import PdfReader, PdfWriter
from rest_framework.test import APITestCase

from ai.models import AIAccountLimit, AIModel, AIUsageEvent, AIUsageScope, AIUsageSettings
from ai.quiz_generator.chunking import plan_chunks
from ai.quiz_generator.errors import QuizGenerationUnavailable
from ai.quiz_generator.quiz_schema import Answer, Question, Quiz
from users.models import AccountLevel, AccountType, User, UserSettings

URL = "/api/ai/quiz-generation/"


def make_pdf(*pages: str) -> bytes:
    """Build a small, valid PDF whose pages hold the given text."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", None, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    page_ids = []
    for text in pages:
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


def pdf_upload(content: bytes | None = None, name="notes.pdf"):
    return SimpleUploadedFile(name, content or make_pdf("Fotosynteza zachodzi w chloroplastach."), "application/pdf")


def generated_quiz(*, questions=None) -> Quiz:
    return Quiz(
        title="Fotosynteza",
        description="Quiz o fotosyntezie",
        questions=questions
        or [
            Question(
                text="Gdzie zachodzi fotosynteza?",
                explanation="W chloroplastach.",
                multiple=False,
                answers=[
                    Answer(text="W chloroplastach", is_correct=True),
                    Answer(text="W mitochondriach", is_correct=False),
                ],
            )
        ],
    )


def completion(parsed, *, prompt_tokens=1000, cached_tokens=200, completion_tokens=300, refusal=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(finish_reason="stop", message=SimpleNamespace(parsed=parsed, refusal=refusal)),
        ],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached_tokens),
        ),
    )


@override_settings(OPENAI_API_KEY="test-key", OPENAI_QUIZ_MODEL="gpt-5.6-luna")
class QuizGenerationAPITests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            email="generator@example.com",
            account_type=AccountType.EMAIL,
            account_level=AccountLevel.BASIC,
        )
        self.client.force_authenticate(self.user)
        self.openai = MagicMock()
        self.openai.chat.completions.parse.return_value = completion(generated_quiz())
        patcher = patch("ai.quiz_generator.service.get_openai_client", return_value=self.openai)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, **data):
        payload = {"pdf_file": pdf_upload(), "question_count": 1, "difficulty": "easy", **data}
        return self.client.post(URL, payload, format="multipart")

    def enable_limits(self, *, session=50000, weekly=250000):
        AIUsageSettings.objects.filter(pk=1).update(limits_enabled=True, staff_bypass_limits=False)
        AIAccountLimit.objects.filter(account_type=AccountType.EMAIL, account_level=AccountLevel.BASIC).update(
            credits_session=session, credits_weekly=weekly
        )

    def test_requires_authentication(self):
        self.client.force_authenticate(None)

        response = self.post()

        self.assertEqual(response.status_code, 401)
        self.openai.chat.completions.parse.assert_not_called()

    def test_generates_quiz_in_current_format_and_records_usage(self):
        response = self.post()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["title"], "Fotosynteza")
        self.assertTrue(response.data["is_ai_generated"])
        [question] = response.data["questions"]
        self.assertEqual(question["type"], "single_choice")
        self.assertEqual(question["order"], 1)
        self.assertTrue(question["is_ai_generated"])
        self.assertEqual([answer["order"] for answer in question["answers"]], [1, 2])
        self.assertNotIn("multiple", question)

        call = self.openai.chat.completions.parse.call_args.kwargs
        self.assertEqual(call["model"], "gpt-5.6-luna")
        self.assertIn("Fotosynteza zachodzi w chloroplastach.", call["messages"][1]["content"])

        event = AIUsageEvent.objects.get(user=self.user)
        self.assertEqual(event.scope, AIUsageScope.QUIZ_GENERATION)
        self.assertEqual(event.model_id, "gpt-5.6-luna")
        self.assertEqual(event.input_tokens, 800)
        self.assertEqual(event.cache_read_tokens, 200)
        self.assertEqual(event.output_tokens, 300)
        self.assertTrue(event.request_id.startswith("quiz-generation:"))

    def test_repeated_generations_are_each_charged(self):
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 200)

        self.assertEqual(AIUsageEvent.objects.filter(user=self.user).count(), 2)

    def test_user_who_disabled_ai_is_rejected_before_provider_call(self):
        UserSettings.objects.create(user=self.user, ai_disabled=True)

        response = self.post()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "ai_disabled")
        self.openai.chat.completions.parse.assert_not_called()

    def test_exhausted_quota_is_rejected_before_provider_call(self):
        self.enable_limits(session=0, weekly=0)
        AIUsageSettings.objects.filter(pk=1).update(grace_buffer_credits=0)

        response = self.post()

        self.assertEqual(response.status_code, 429)
        self.assertFalse(response.data["allowed"])
        self.openai.chat.completions.parse.assert_not_called()

    def test_unavailable_model_is_rejected_before_provider_call(self):
        AIModel.objects.filter(provider="openai").update(active=False)

        response = self.post()

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["exceeded_window"], "model_unavailable")
        self.openai.chat.completions.parse.assert_not_called()

    def test_model_outside_the_users_account_level_is_not_used(self):
        with override_settings(OPENAI_QUIZ_MODEL="gpt-5.6-sol"):
            response = self.post()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotEqual(self.openai.chat.completions.parse.call_args.kwargs["model"], "gpt-5.6-sol")

    def test_missing_api_key_returns_service_unavailable(self):
        with patch(
            "ai.quiz_generator.service.get_openai_client",
            side_effect=QuizGenerationUnavailable("not_configured", "Quiz generation is not configured."),
        ):
            response = self.post()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["code"], "not_configured")

    def test_non_pdf_upload_returns_bad_request(self):
        response = self.post(pdf_file=pdf_upload(b"not a pdf at all"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "invalid_pdf")
        self.openai.chat.completions.parse.assert_not_called()

    def test_malformed_pdf_returns_bad_request(self):
        response = self.post(pdf_file=pdf_upload(b"%PDF-1.4\n1 0 obj << /Type /Catalog"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "invalid_pdf")

    def test_password_protected_pdf_returns_bad_request(self):
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(make_pdf("Tajne notatki"))))
        writer.encrypt("secret")
        output = io.BytesIO()
        writer.write(output)

        response = self.post(pdf_file=pdf_upload(output.getvalue()))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "encrypted_pdf")

    def test_pdf_without_text_returns_bad_request(self):
        response = self.post(pdf_file=pdf_upload(make_pdf("")))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "no_text")

    @patch("ai.serializers.MAX_PDF_SIZE_BYTES", 10)
    def test_oversized_pdf_is_rejected(self):
        response = self.post()

        self.assertEqual(response.status_code, 400)
        self.assertIn("pdf_file", response.data)

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_failed_chunk_still_records_usage_of_completed_calls(self):
        self.openai.chat.completions.parse.side_effect = [
            completion(generated_quiz()),
            APIConnectionError(request=MagicMock()),
        ]
        pdf = make_pdf(*(f"Rozdzial {index}. " + "Tresc rozdzialu o fotosyntezie. " * 8 for index in range(2)))

        with patch("ai.quiz_generator.service.MAX_PARALLEL_CALLS", 1):
            response = self.post(pdf_file=pdf_upload(pdf), question_count=2)

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["code"], "generation_failed")
        self.assertEqual(self.openai.chat.completions.parse.call_count, 2)
        self.assertEqual(AIUsageEvent.objects.filter(user=self.user).count(), 1)

    def test_refusal_records_usage_and_fails(self):
        self.openai.chat.completions.parse.return_value = completion(None, refusal="I can't help with that.")

        response = self.post()

        self.assertEqual(response.status_code, 502)
        event = AIUsageEvent.objects.get(user=self.user)
        self.assertEqual(event.error, "refusal")
        self.assertEqual(event.output_tokens, 300)

    def test_truncated_output_records_usage_and_fails(self):
        self.openai.chat.completions.parse.side_effect = LengthFinishReasonError(
            completion=completion(None, completion_tokens=4096)
        )

        response = self.post()

        self.assertEqual(response.status_code, 502)
        event = AIUsageEvent.objects.get(user=self.user)
        self.assertEqual(event.finish_reason, "length")
        self.assertEqual(event.output_tokens, 4096)

    def test_invalid_generated_questions_are_dropped(self):
        valid = generated_quiz().questions[0]
        no_correct = Question(
            text="Pytanie bez poprawnej odpowiedzi",
            explanation="",
            multiple=False,
            answers=[Answer(text="A", is_correct=False), Answer(text="B", is_correct=False)],
        )
        one_answer = Question(
            text="Za mało odpowiedzi", explanation="", multiple=True, answers=[Answer(text="A", is_correct=True)]
        )
        multiple = Question(
            text="Które zachodzą w roślinach?",
            explanation="",
            multiple=True,
            answers=[Answer(text="Fotosynteza", is_correct=True), Answer(text="Oddychanie", is_correct=True)],
        )
        self.openai.chat.completions.parse.return_value = completion(
            generated_quiz(questions=[no_correct, valid, one_answer, multiple])
        )

        response = self.post(question_count=4)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([question["order"] for question in response.data["questions"]], [1, 2])
        self.assertEqual(
            [question["type"] for question in response.data["questions"]], ["single_choice", "multiple_choice"]
        )

    def test_no_valid_questions_returns_bad_gateway(self):
        invalid = Question(text="", explanation="", multiple=False, answers=[])
        self.openai.chat.completions.parse.return_value = completion(generated_quiz(questions=[invalid]))

        response = self.post()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["code"], "no_questions")


class QuizGenerationPlanTests(SimpleTestCase):
    def test_spreads_questions_over_all_chunks(self):
        plan = plan_chunks(["a", "b", "c"], 7, max_calls=8)

        self.assertEqual(plan, [("a", 3), ("b", 2), ("c", 2)])

    def test_samples_chunks_evenly_when_there_are_more_than_calls(self):
        chunks = [str(index) for index in range(10)]

        plan = plan_chunks(chunks, 4, max_calls=8)

        self.assertEqual([chunk for chunk, _ in plan], ["0", "3", "6", "9"])
        self.assertEqual(sum(count for _, count in plan), 4)

    def test_caps_provider_calls(self):
        plan = plan_chunks([str(index) for index in range(20)], 50, max_calls=8)

        self.assertEqual(len(plan), 8)
        self.assertEqual(sum(count for _, count in plan), 50)
