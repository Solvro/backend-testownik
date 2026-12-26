from datetime import UTC, date, datetime
from unittest.mock import patch

from constance.forms import FIELDS
from constance.test import override_config
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from rest_framework.test import APITestCase
from unfold.widgets import UnfoldBooleanSwitchWidget

from users.models import Term
from wrapped.models import WrappedReport

URL = "/api/wrapped/"
SUMMER = "2025/26-L"
WINTER = "2026/27-Z"


def at(*when):
    """Run with the clock set to a UTC time."""
    return patch("django.utils.timezone.now", return_value=datetime(*when, tzinfo=UTC))


@override_config(WRAPPED_ENABLED=True, WRAPPED_CURRENT_TERM=WINTER, WRAPPED_OPENS_AT=date(2027, 3, 1))
class WrappedTermTests(APITestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="user@example.com", is_staff=True)
        self.other = get_user_model().objects.create_user(email="other@example.com")
        self.client.force_authenticate(self.user)
        for term_id, start, finish in (
            ("2025/26-Z", date(2025, 10, 1), date(2026, 2, 22)),
            (SUMMER, date(2026, 2, 23), date(2026, 9, 30)),
            (WINTER, date(2026, 10, 1), date(2027, 2, 28)),
            ("2026/27-L", date(2027, 3, 1), date(2027, 9, 30)),
        ):
            Term.objects.create(id=term_id, name=term_id, start_date=start, finish_date=finish)

    def report(self, term_id, user=None, **fields):
        return WrappedReport.objects.create(user=user or self.user, term_id=term_id, **fields)

    def assert_code(self, params, code, url=URL):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["errors"][0]["code"], code)

    @at(2027, 3, 2)
    def test_each_term_returns_its_own_report(self, _now):
        self.report(SUMMER, total_answers=10)
        self.report(WINTER, total_answers=20)
        for term_id, answers in ((SUMMER, 10), (WINTER, 20)):
            data = self.client.get(URL, {"term": term_id}).json()
            self.assertEqual(data["term"], term_id)
            self.assertEqual(data["volume"]["total_answers"], answers)

    @at(2027, 2, 28, 22, 59, 59)  # 23:59:59 in Warsaw
    def test_the_current_term_is_not_served_before_it_opens(self, _now):
        self.report(SUMMER, total_answers=10)
        self.report(WINTER, total_answers=20)
        WrappedReport.objects.create(term_id=WINTER, is_global=True)
        self.assert_code({"term": WINTER}, "wrapped_not_open")
        self.assert_code({"term": WINTER}, "wrapped_not_open", url=f"{URL}global/")
        self.assertEqual(self.client.get(URL).json()["term"], SUMMER)
        self.assertTrue(self.client.get(f"{URL}global/").json()["is_empty"])

    @at(2027, 2, 28, 23)
    def test_the_current_term_opens_at_midnight_local_time(self, _now):
        self.report(WINTER, total_answers=20)
        self.assertEqual(self.client.get(URL, {"term": WINTER}).status_code, 200)
        self.assertEqual(self.client.get(URL).json()["term"], WINTER)

    @at(2027, 3, 2)
    def test_the_switch_applies_only_to_the_current_term(self, _now):
        self.report(SUMMER)
        self.report(WINTER)
        with override_config(WRAPPED_ENABLED=False):
            self.assertEqual(self.client.get(URL, {"term": SUMMER}).status_code, 200)
            self.assert_code({"term": WINTER}, "wrapped_disabled")
            self.assert_code({}, "wrapped_disabled")

    @at(2027, 3, 2)
    def test_terms_without_a_wrapped(self, _now):
        self.report(SUMMER, user=self.other)
        for term_id in ("2025/26-Z", "2019/20-Z", "2025/26", "WINDYKACJA", ""):
            with self.subTest(term_id):
                self.assert_code({"term": term_id}, "wrapped_unknown_term")
        self.assert_code({"term": "2026/27-L"}, "wrapped_not_open")
        # Open, but the reports have not been generated yet.
        self.assert_code({"term": WINTER}, "wrapped_not_open")

    def test_someone_without_activity_gets_the_empty_state_of_that_term(self):
        self.report(SUMMER, user=self.other)
        data = self.client.get(URL, {"term": SUMMER}).json()
        self.assertTrue(data["is_empty"])
        self.assertEqual(data["term"], SUMMER)

    def test_responses_are_not_stored(self):
        self.report(SUMMER)
        for params in ({"term": SUMMER}, {"term": "unknown"}):
            header = self.client.get(URL, params)["Cache-Control"]
            self.assertIn("private", header)
            self.assertIn("no-store", header)


class WrappedSettingsTests(SimpleTestCase):
    def test_admin_fields(self):
        flag, flag_options = FIELDS[bool]
        self.assertIsInstance(flag(**flag_options).widget, UnfoldBooleanSwitchWidget)
        term, term_options = FIELDS["semester_id"]
        self.assertEqual(term(**term_options).clean(WINTER), WINTER)
        with self.assertRaises(ValidationError):
            term(**term_options).clean("2026/27")
