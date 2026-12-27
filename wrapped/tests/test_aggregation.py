from datetime import date, datetime, timedelta

from django.contrib.admin.sites import site
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from quizzes.models import AnswerRecord, Question, Quiz, QuizSession
from users.models import Term
from wrapped.aggregation import build_user_report, compute_ranking, term_window
from wrapped.models import WrappedReport

User = get_user_model()


class WrappedAggregationTests(TestCase):
    def setUp(self):
        self.term = Term.objects.create(
            id="2026/27-Z", name="Winter", start_date=date(2026, 10, 1), finish_date=date(2027, 2, 28)
        )
        self.user = User.objects.create_user(email="user@example.com")
        self.quiz = Quiz.objects.create(title="Quiz", creator=self.user, folder=self.user.root_folder)
        self.question = Question.objects.create(quiz=self.quiz, order=1, text="Question")
        self.start_session(self.user)

    def start_session(self, user):
        session = QuizSession.objects.create(quiz=self.quiz, user=user, study_time=timedelta(minutes=5))
        QuizSession.objects.filter(pk=session.pk).update(started_at=self.local(2026, 10, 2, 12))
        return session

    def local(self, *args, fold=0):
        return datetime(*args, tzinfo=timezone.get_current_timezone(), fold=fold)

    def answer(self, when, correct=True, session=None):
        record = AnswerRecord.objects.create(
            session=session or QuizSession.objects.get(user=self.user), question=self.question, was_correct=correct
        )
        AnswerRecord.objects.filter(pk=record.pk).update(answered_at=when)

    def build(self):
        ranking = compute_ranking(*term_window(self.term))
        self.assertTrue(build_user_report(self.user.pk, self.term, ranking[self.user.pk]))
        return WrappedReport.objects.get(user=self.user).to_payload()

    def test_answers_are_counted_per_week_and_local_hour(self):
        self.answer(self.local(2026, 10, 1, 0, 0))
        self.answer(self.local(2026, 10, 7, 23, 59), correct=False)
        self.answer(self.local(2026, 10, 8, 0, 0))
        # 02:30 happens twice when the clocks go back.
        self.answer(self.local(2026, 10, 25, 2, 30))
        self.answer(self.local(2026, 10, 25, 2, 30, fold=1), correct=False)
        self.answer(self.local(2027, 2, 28, 23, 59))
        self.answer(self.local(2027, 3, 1, 0, 0))  # The next term.

        data = self.build()
        activity = data["activity"]
        self.assertEqual(
            (activity["start"], activity["end"], activity["weeks"]),
            ("2026-10-01", "2027-02-28", 22),
        )
        self.assertEqual(len(activity["total"]), 22 * 24)
        filled = {
            divmod(index, 24): (total, activity["correct"][index])
            for index, total in enumerate(activity["total"])
            if total
        }
        self.assertEqual(
            filled,
            {(0, 0): (1, 1), (0, 23): (1, 0), (1, 0): (1, 1), (3, 2): (2, 1), (21, 23): (1, 1)},
        )
        self.assertEqual(sum(activity["total"]), data["volume"]["total_answers"])
        self.assertEqual(sum(activity["correct"]), data["accuracy"]["correct"])
        self.assertEqual(data["study_time"]["active_days"], 5)

    def test_sessions_without_answers_have_no_active_days(self):
        data = self.build()
        self.assertEqual(data["study_time"], {"total_minutes": 5, "active_days": 0})
        self.assertEqual(sum(data["activity"]["total"]), 0)

    def test_creator_impact_needs_enough_people(self):
        for index in range(4):
            session = self.start_session(User.objects.create_user(email=f"student{index}@example.com"))
            self.answer(self.local(2026, 11, 3, 10), session=session)
        self.assertIsNone(self.build()["creator_impact"])

        session = self.start_session(User.objects.create_user(email="student4@example.com"))
        self.answer(self.local(2026, 11, 3, 10), session=session)
        self.assertEqual(self.build()["creator_impact"]["people"], 5)

    def test_admin_does_not_show_the_activity_log(self):
        self.build()
        report = WrappedReport.objects.get(user=self.user)
        admin = site._registry[WrappedReport]
        request = self.client.request().wsgi_request
        request.user = User.objects.create_superuser(email="admin@example.com", password="x")
        self.assertNotIn("activity", admin.get_form(request, report).base_fields)
