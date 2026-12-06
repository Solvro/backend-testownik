from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from ai.models import AIAccountLimit, AIRequest, AIUsageEvent
from users.models import AccountLevel, AccountType, User

URL = reverse("ai_generate_quiz")
MODEL = "gpt-5.6-luna"
FAKE_QUIZ = {"questions": [{"question": "Q?", "answers": [{"answer": "A", "correct": True}]}]}
FAKE_USAGE = {"model": MODEL, "input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 0}


def pdf():
    return SimpleUploadedFile("a.pdf", b"%PDF-1.4 fake", content_type="application/pdf")


@override_settings(OPENAI_QUIZ_MODEL=MODEL)
class GenerateQuizTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="quiz-test@example.com",
            password="test-password",
            first_name="Test",
            last_name="User",
            account_type=AccountType.EMAIL,
            account_level=AccountLevel.BASIC,
        )
        AIAccountLimit.objects.update_or_create(
            account_type=AccountType.EMAIL,
            account_level=AccountLevel.BASIC,
            defaults={"credits_session": 1_000_000, "credits_weekly": 1_000_000},
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def post(self, request_id="req-1"):
        return self.client.post(
            URL,
            {"pdf_file": pdf(), "request_id": request_id, "question_count": 1},
            format="multipart",
        )

    @override_settings(OPENAI_QUIZ_MODEL="does-not-exist")
    @patch("ai.services.generate_quiz")
    def test_unknown_model_does_not_call_provider(self, generate):
        response = self.post()
        self.assertEqual(response.status_code, 400)
        generate.assert_not_called()
        self.assertFalse(AIRequest.objects.exists())

    @patch("ai.services.generate_quiz")
    @patch("ai.services.check_quota", return_value={"allowed": False, "resets_at": None})
    def test_quota_exceeded(self, _quota, generate):
        response = self.post()
        self.assertEqual(response.status_code, 429)
        generate.assert_not_called()

    @patch("ai.services.get_openai_client")
    @patch("ai.services.generate_quiz", return_value=(FAKE_QUIZ, FAKE_USAGE))
    @patch("ai.services.read_pdf", return_value="Some text.\n\nMore text.")
    @patch("ai.services.check_file_size")
    def test_success_records_usage(self, *_mocks):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AIRequest.objects.get(request_id="req-1").status, AIRequest.Status.COMPLETED)
        self.assertTrue(AIUsageEvent.objects.filter(request_id="req-1", user=self.user).exists())

    @patch("ai.services.get_openai_client")
    @patch("ai.services.generate_quiz", side_effect=RuntimeError("boom"))
    @patch("ai.services.read_pdf", return_value="Some text.")
    @patch("ai.services.check_file_size")
    def test_failure_marks_request_failed_and_allows_retry(self, *_mocks):
        with self.assertRaises(RuntimeError):
            self.post()
        self.assertEqual(AIRequest.objects.get(request_id="req-1").status, AIRequest.Status.FAILED)
        self.assertFalse(AIUsageEvent.objects.exists())
