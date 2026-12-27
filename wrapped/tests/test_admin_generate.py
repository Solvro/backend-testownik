from datetime import date, datetime, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from quizzes.models import AnswerRecord, Question, Quiz, QuizSession
from users.models import Term
from wrapped.models import WrappedReport

User = get_user_model()


class GenerateReportsTests(TestCase):
    def setUp(self):
        self.url = reverse("admin:wrapped_wrappedreport_generate")
        self.client.force_login(User.objects.create_superuser(email="admin@example.com", password="pass12345"))
        self.term = Term.objects.create(
            id="2024/25-Z", name="Winter", start_date=date(2024, 10, 1), finish_date=date(2025, 2, 28)
        )
        self.active = self.create_active("active@example.com")
        self.other = self.create_active("other@example.com")
        self.idle = User.objects.create_user(email="idle@example.com")

    def create_active(self, email):
        user = User.objects.create_user(email=email)
        when = datetime(2024, 11, 5, 12, tzinfo=timezone.get_current_timezone())
        quiz = Quiz.objects.create(title="Quiz", creator=user, folder=user.root_folder)
        question = Question.objects.create(quiz=quiz, order=1, text="Question")
        session = QuizSession.objects.create(quiz=quiz, user=user, study_time=timedelta(minutes=5))
        QuizSession.objects.filter(pk=session.pk).update(started_at=when)
        record = AnswerRecord.objects.create(session=session, question=question, was_correct=True)
        AnswerRecord.objects.filter(pk=record.pk).update(answered_at=when)
        return user

    def generate(self, *users, term="2024/25-Z"):
        return self.client.post(self.url, {"users": [str(user.pk) for user in users], "term": term}, follow=True)

    def test_the_list_links_to_the_form(self):
        self.assertContains(self.client.get(reverse("admin:wrapped_wrappedreport_changelist")), self.url)
        self.assertContains(self.client.get(self.url), "2024/25-Z")

    def test_only_the_chosen_people_get_a_report(self):
        response = self.generate(self.active, self.idle)

        report = WrappedReport.objects.get()
        self.assertEqual((report.user, report.term, report.total_answers), (self.active, self.term, 1))
        self.assertContains(response, "Generated for 2024/25-Z")
        self.assertContains(response, "no activity in 2024/25-Z")

    def test_an_existing_report_is_replaced(self):
        WrappedReport.objects.create(user=self.active, term=self.term, total_answers=99)

        self.generate(self.active)

        self.assertEqual(WrappedReport.objects.get().total_answers, 1)

    def regenerate(self, report):
        return self.client.get(reverse("admin:wrapped_wrappedreport_regenerate", args=[report.pk]), follow=True)

    def test_one_report_is_regenerated(self):
        report = WrappedReport.objects.create(user=self.active, term=self.term, total_answers=99)
        other = WrappedReport.objects.create(user=self.other, term=self.term, total_answers=99)

        self.assertContains(self.regenerate(report), "Report regenerated.")

        report.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((report.total_answers, other.total_answers), (1, 99))

    def test_the_global_report_is_regenerated(self):
        report = WrappedReport.objects.create(is_global=True, term=self.term, total_answers=99)

        self.regenerate(report)

        report.refresh_from_db()
        self.assertEqual(report.total_answers, 2)

    def test_a_report_without_activity_is_kept(self):
        report = WrappedReport.objects.create(user=self.idle, term=self.term, total_answers=99)

        self.assertContains(self.regenerate(report), "Not regenerated")

        report.refresh_from_db()
        self.assertEqual(report.total_answers, 99)

    def test_a_semester_that_has_not_started_is_refused(self):
        Term.objects.create(id="2098/99-Z", name="Future", start_date=date(2098, 10, 1), finish_date=date(2099, 2, 28))

        self.generate(self.active, term="2098/99-Z")

        self.assertFalse(WrappedReport.objects.exists())

    def test_viewing_reports_is_not_enough(self):
        staff = User.objects.create_user(email="staff@example.com", is_staff=True)
        staff.user_permissions.add(
            *Permission.objects.filter(codename__in=["view_wrappedreport", "add_wrappedreport", "view_user"])
        )
        self.client.force_login(staff)

        report = WrappedReport.objects.create(user=self.active, term=self.term, total_answers=99)

        self.assertEqual(self.client.post(self.url, {}).status_code, 403)
        self.assertEqual(self.regenerate(report).status_code, 403)
        report.refresh_from_db()
        self.assertEqual(report.total_answers, 99)
