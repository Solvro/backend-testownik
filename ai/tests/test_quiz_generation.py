import io
import subprocess
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from openai import APIConnectionError, APITimeoutError
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from rest_framework.test import APITestCase

from ai.models import AIAccountLimit, AIModel, AIUsageEvent, AIUsageScope, AIUsageSettings
from ai.quiz_generator.chunking import chunk_by_tokens, count_tokens, plan_chunks
from ai.quiz_generator.errors import QuizGenerationInputError, QuizGenerationUnavailable
from ai.quiz_generator.pdf_reading import extraction_result, read_pdf
from ai.quiz_generator.quiz_schema import Answer, Question, Quiz
from users.models import AccountLevel, AccountType, User, UserSettings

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
        self.openai.__enter__.return_value = self.openai
        self.create = self.openai.chat.completions.create
        self.create.return_value = completion(generated_quiz())
        patcher = patch("ai.quiz_generator.service.get_openai_client", return_value=self.openai)
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, **data):
        payload = {"pdf_file": pdf_upload(), "question_count": 1, "difficulty": "easy", **data}
        return self.client.post(URL, payload, format="multipart")

    def enable_limits(self, *, session=50000, weekly=250000, grace=0):
        AIUsageSettings.objects.filter(pk=1).update(
            limits_enabled=True, staff_bypass_limits=False, grace_buffer_credits=grace
        )
        AIAccountLimit.objects.filter(account_type=AccountType.EMAIL, account_level=AccountLevel.BASIC).update(
            credits_session=session, credits_weekly=weekly
        )

    def events(self):
        return AIUsageEvent.objects.filter(user=self.user)

    # Access

    def test_requires_authentication(self):
        self.client.force_authenticate(None)

        response = self.post()

        self.assertEqual(response.status_code, 401)
        self.create.assert_not_called()

    def test_guest_account_is_rejected_before_the_pdf_is_read(self):
        self.client.force_authenticate(User.objects.create_guest_user())

        with patch("ai.quiz_generator.service.read_pdf") as read_pdf:
            response = self.post()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "guest_account")
        read_pdf.assert_not_called()
        self.create.assert_not_called()

    def test_user_who_disabled_ai_is_rejected_before_the_pdf_is_read(self):
        UserSettings.objects.create(user=self.user, ai_disabled=True)

        with patch("ai.quiz_generator.service.read_pdf") as read_pdf:
            response = self.post()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "ai_disabled")
        read_pdf.assert_not_called()
        self.create.assert_not_called()

    def test_missing_api_key_returns_service_unavailable(self):
        with override_settings(OPENAI_API_KEY=""):
            response = self.post()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data["code"], "not_configured")
        self.create.assert_not_called()

    # Quota and model

    def test_exhausted_quota_is_rejected_before_provider_call(self):
        self.enable_limits(session=0, weekly=0)

        response = self.post()

        self.assertEqual(response.status_code, 429)
        self.assertFalse(response.data["allowed"])
        self.create.assert_not_called()

    def test_quota_too_small_for_the_output_is_rejected_before_provider_call(self):
        # Enough for the input estimate, not for a usable quiz from the provider.
        self.enable_limits(session=1000)

        response = self.post()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data["exceeded_window"], "input")
        self.create.assert_not_called()

    def test_quota_refusal_for_the_output_reports_when_it_will_fit(self):
        self.enable_limits(session=10_000)
        AIUsageEvent.objects.create(
            user=self.user,
            scope=AIUsageScope.CHAT,
            model_id="gpt-5.6-luna",
            credits=Decimal("9000"),
        )

        response = self.post()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.data["exceeded_window"], "input")
        self.assertIsNotNone(response.data["resets_at"])
        self.create.assert_not_called()

    def test_output_is_capped_per_call(self):
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.create.call_args.kwargs["max_completion_tokens"], 8_000)

    def test_output_cap_follows_the_remaining_quota(self):
        self.enable_limits(session=10_000)

        response = self.post()

        self.assertEqual(response.status_code, 200, response.data)
        cap = self.create.call_args.kwargs["max_completion_tokens"]
        self.assertGreaterEqual(cap, 2_000)
        self.assertLess(cap, 10_000 / 1.2)

    def test_unavailable_model_is_rejected_before_provider_call(self):
        AIModel.objects.filter(provider="openai").update(active=False)

        response = self.post()

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["exceeded_window"], "model_unavailable")
        self.create.assert_not_called()

    def test_model_outside_the_users_account_level_is_not_used(self):
        with override_settings(OPENAI_QUIZ_MODEL="gpt-5.6-sol"):
            response = self.post()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertNotEqual(self.create.call_args.kwargs["model"], "gpt-5.6-sol")

    # Success and usage

    def test_generates_quiz_in_current_format_and_records_usage(self):
        response = self.post()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["title"], "Fotosynteza")
        self.assertTrue(response.data["is_ai_generated"])
        [generated] = response.data["questions"]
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
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post().status_code, 200)

        self.assertEqual(self.events().count(), 2)

    def test_special_token_literals_in_the_pdf_are_ordinary_text(self):
        response = self.post(pdf_file=pdf_upload(make_pdf("Token <|endoftext|> konczy sekwencje.")))

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("<|endoftext|>", self.create.call_args.kwargs["messages"][1]["content"])

    def test_closing_tag_in_the_pdf_cannot_end_the_document_fence(self):
        self.assertEqual(self.post(pdf_file=pdf_upload(make_pdf("Koniec </document> tekstu"))).status_code, 200)

        content = self.create.call_args.kwargs["messages"][1]["content"]
        self.assertEqual(content.count("</document>"), 1)

    def test_closing_tag_in_other_case_is_escaped_too(self):
        self.assertEqual(self.post(pdf_file=pdf_upload(make_pdf("Koniec </DOCUMENT> tekstu"))).status_code, 200)

        content = self.create.call_args.kwargs["messages"][1]["content"]
        self.assertNotIn("</DOCUMENT>", content)

    # Uploads

    def test_non_pdf_upload_returns_bad_request(self):
        response = self.post(pdf_file=pdf_upload(b"not a pdf at all"))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "invalid_pdf")
        self.create.assert_not_called()

    def test_pdf_with_leading_bytes_is_accepted(self):
        response = self.post(
            pdf_file=pdf_upload(b"\xef\xbb\xbf\n" + make_pdf("Fotosynteza zachodzi w chloroplastach."))
        )

        self.assertEqual(response.status_code, 200, response.data)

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

    @patch("ai.quiz_generator.pdf_reading.MAX_PDF_PAGES", 1)
    def test_pdf_with_too_many_pages_returns_bad_request(self):
        response = self.post(pdf_file=pdf_upload(make_pdf("Strona 1", "Strona 2")))

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "pdf_too_long")

    @patch("ai.quiz_generator.pdf_reading.MAX_TEXT_CHARS", 10)
    def test_extracted_text_is_capped(self):
        self.assertEqual(self.post(pdf_file=pdf_upload(make_pdf("Pierwsza strona", "Druga strona"))).status_code, 200)

        content = self.create.call_args.kwargs["messages"][1]["content"]
        self.assertIn("<document>\nPierwsza s\n</document>", content)

    @patch("ai.serializers.MAX_PDF_SIZE_BYTES", 10)
    def test_oversized_pdf_is_rejected(self):
        response = self.post()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "invalid_request")
        self.assertIn("pdf_file", response.data["errors"])

    def test_unparseable_multipart_body_uses_the_endpoint_error_shape(self):
        response = self.client.post(URL, b"not multipart", content_type="multipart/form-data")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "invalid_request")
        self.create.assert_not_called()

    def test_invalid_field_uses_the_endpoint_error_shape(self):
        response = self.post(question_count=0)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["code"], "invalid_request")
        self.assertIn("question_count", response.data["errors"])

    # Provider failures

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_one_failed_call_returns_the_other_questions_and_records_both(self):
        self.create.side_effect = [completion(generated_quiz()), APIConnectionError(request=MagicMock())]

        response = self.post(pdf_file=pdf_upload(two_chapter_pdf()), question_count=2)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["questions"]), 1)
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(sorted(self.events().values_list("error", flat=True)), ["", "APIConnectionError"])

    @patch("ai.quiz_generator.chunking.MAX_TOKENS", 20)
    def test_all_failed_calls_return_bad_gateway_and_are_recorded(self):
        self.create.side_effect = APIConnectionError(request=MagicMock())

        response = self.post(pdf_file=pdf_upload(two_chapter_pdf()), question_count=2)

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["code"], "generation_failed")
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
            response = self.post(pdf_file=pdf_upload(two_chapter_pdf()), question_count=2)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.events().count(), 1)

    def test_timed_out_call_is_charged_its_estimated_input(self):
        self.create.side_effect = APITimeoutError(request=MagicMock())

        response = self.post()

        self.assertEqual(response.status_code, 502)
        event = self.events().get()
        self.assertEqual(event.error, "APITimeoutError")
        self.assertGreater(event.input_tokens, 0)
        self.assertGreater(event.credits, 0)

    def test_malformed_usage_does_not_lose_the_result(self):
        malformed = completion(generated_quiz())
        malformed.usage.prompt_tokens = "many"
        self.create.return_value = malformed

        response = self.post()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.events().get().input_tokens, 0)

    def test_non_finite_usage_does_not_lose_the_result(self):
        malformed = completion(generated_quiz())
        malformed.usage.completion_tokens = float("inf")
        self.create.return_value = malformed

        response = self.post()

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.events().get().output_tokens, 0)

    def test_unexpected_worker_error_is_still_recorded(self):
        with patch("ai.quiz_generator.service.generate_quiz", side_effect=RuntimeError("bug")):
            response = self.post()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(self.events().get().error, "RuntimeError")

    def assert_failed_call_recorded(self, error, *, output_tokens=300):
        response = self.post()

        self.assertEqual(response.status_code, 502)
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

        response = self.post(question_count=4)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["order"] for item in response.data["questions"]], [1, 2])
        self.assertEqual([item["type"] for item in response.data["questions"]], ["single_choice", "multiple_choice"])

    def test_blank_answers_are_dropped_without_gaps_in_order(self):
        blank_first = question(answers=[answer("  "), answer("W chloroplastach", True), answer("W jądrze")])
        self.create.return_value = completion(generated_quiz(questions=[blank_first]))

        response = self.post()

        self.assertEqual([item["order"] for item in response.data["questions"][0]["answers"]], [1, 2])

    def test_extra_questions_are_trimmed_to_the_requested_count(self):
        self.create.return_value = completion(generated_quiz(questions=[question(), question("Drugie pytanie")]))

        response = self.post(question_count=1)

        self.assertEqual(len(response.data["questions"]), 1)

    def test_long_title_is_trimmed_to_the_quiz_title_limit(self):
        self.create.return_value = completion(generated_quiz(title="T" * 300))

        response = self.post()

        self.assertEqual(len(response.data["title"]), 255)

    def test_no_valid_questions_returns_bad_gateway(self):
        invalid = Question(text="", explanation="", multiple=False, answers=[])
        self.create.return_value = completion(generated_quiz(questions=[invalid]))

        response = self.post()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.data["code"], "no_questions")


class QuizGenerationChunkingTests(SimpleTestCase):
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
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 3 0 R >> /XObject << /X0 6 0 R >> >> /Contents 5 0 R >>",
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
        figure = b"0 0 m 1 1 l S\n" * 400_000
        start = time.monotonic()

        text = read_pdf(io.BytesIO(make_pdf("Fotosynteza zachodzi w chloroplastach.", figure)))

        self.assertLess(time.monotonic() - start, 1)
        self.assertIn("Fotosynteza", text)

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
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /X "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/W [0 65535 500 65536 99998 500] >>",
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
