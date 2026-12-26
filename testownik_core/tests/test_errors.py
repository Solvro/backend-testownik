from unittest.mock import patch

from constance.test import override_config
from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APITestCase


class StandardizedErrorsTests(APITestCase):
    def assert_standardized_error(self, response, expected_type, expected_code):
        data = response.json()
        self.assertEqual(data["type"], expected_type)
        self.assertIsInstance(data["errors"], list)
        self.assertTrue(data["errors"])
        self.assertEqual(data["errors"][0]["code"], expected_code)
        self.assertIn("detail", data["errors"][0])
        self.assertIn("attr", data["errors"][0])

    def test_400_bad_request_returns_standardized_envelope(self):
        response = self.client.post("/api/token/", {})

        self.assertEqual(response.status_code, 400)
        data = response.json()

        self.assertEqual(data["type"], "validation_error")
        self.assertIsInstance(data["errors"], list)
        self.assertGreater(len(data["errors"]), 0)

        error = data["errors"][0]

        self.assertIn("code", error)
        self.assertIn("detail", error)
        self.assertIn("attr", error)

    def test_401_unauthorized_returns_standardized_envelope(self):
        response = self.client.get("/api/quizzes/")

        self.assertEqual(response.status_code, 401)
        data = response.json()

        self.assertEqual(data["type"], "client_error")

        error = data["errors"][0]
        self.assertEqual(error["code"], "not_authenticated")
        self.assertIn("detail", error)
        self.assertIn("attr", error)

    def test_403_forbidden_returns_standardized_envelope(self):
        User = get_user_model()
        user = User.objects.create_user(email="test_403@example.com", password="testpassword")
        self.client.force_authenticate(user=user)

        with patch("oauth_integrations.views.AuthorizedAppsViewSet.list", side_effect=PermissionDenied):
            response = self.client.get("/api/oauth/authorized-apps/")

            self.assertEqual(response.status_code, 403)
            data = response.json()

            self.assertEqual(data["type"], "client_error")

            error = data["errors"][0]
            self.assertEqual(error["code"], "permission_denied")
            self.assertIn("detail", error)
            self.assertIn("attr", error)

    def test_404_not_found_returns_standardized_envelope(self):
        response = self.client.get("/api/quizzes/does_not_exist/")

        self.assertEqual(response.status_code, 404)
        data = response.json()

        self.assertEqual(data["type"], "client_error")
        self.assertIsInstance(data["errors"], list)
        self.assertGreater(len(data["errors"]), 0)

        error = data["errors"][0]
        self.assertEqual(error["code"], "not_found")
        self.assertIn("detail", error)
        self.assertIn("attr", error)

    def test_grades_validation_error_returns_standardized_envelope(self):
        user = get_user_model().objects.create_user(email="grades-errors@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.get("/api/grades/")

        self.assertEqual(response.status_code, 400)
        self.assert_standardized_error(response, "validation_error", "invalid")

    @override_config(WRAPPED_ENABLED=False)
    def test_wrapped_not_found_returns_standardized_envelope(self):
        user = get_user_model().objects.create_user(
            email="wrapped-errors@example.com",
            is_staff=True,
        )
        self.client.force_authenticate(user=user)

        response = self.client.get("/api/wrapped/global/")

        self.assertEqual(response.status_code, 404)
        self.assert_standardized_error(response, "client_error", "wrapped_disabled")

    @override_settings(DEBUG=False)
    def test_unmatched_api_route(self):
        response = self.client.get("/api/nonexistent/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.json(),
            {"type": "client_error", "errors": [{"code": "not_found", "detail": "Not found.", "attr": None}]},
        )
        self.assertTrue(self.client.get("/nonexistent/")["Content-Type"].startswith("text/html"))

    @override_config(MAINTENANCE_MODE=True)
    def test_maintenance(self):
        response = self.client.get("/api/status/")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["type"], "server_error")
        self.assertEqual(response.json()["errors"][0]["code"], "maintenance")

    def test_invalid_transfer_target_does_not_delete_the_user(self):
        user = get_user_model().objects.create_user(email="transfer@example.com")
        self.client.force_authenticate(user)
        for payload_format, value in (
            ("json", "malformed"),
            ("json", ""),
            ("json", None),
            ("json", str(user.pk)),
            ("multipart", ""),
        ):
            with self.subTest(payload_format=payload_format, value=value):
                response = self.client.post(
                    "/api/user/delete-account/", {"transfer_to_user_id": value}, format=payload_format
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["errors"][0]["attr"], "transfer_to_user_id")
                self.assertTrue(get_user_model().objects.filter(pk=user.pk).exists())

    def test_reporting_a_missing_quiz(self):
        self.client.force_authenticate(get_user_model().objects.create_user(email="report@example.com"))
        missing = "00000000-0000-0000-0000-000000000000"
        response = self.client.post(
            "/api/report-question-issue/", {"quiz_id": missing, "question_id": missing, "issue": "typo"}, format="json"
        )
        self.assertEqual(response.status_code, 404)
        self.assert_standardized_error(response, "client_error", "not_found")
