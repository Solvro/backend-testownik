from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django_tasks_db.models import DBTaskResult
from rest_framework import status
from rest_framework.test import APIClient

from notifications.models import DeliveryStatus, Notification
from quizzes.models import Quiz, SharedQuiz
from quizzes.tasks import send_quiz_shared_emails_task
from users.models import StudyGroup, UserSettings

User = get_user_model()


# These tests exercise the durable queue, which DEBUG would otherwise replace with inline execution.
@override_settings(
    TASKS={**settings.TASKS, "background": {"BACKEND": "django_tasks_db.DatabaseBackend", "QUEUES": ["emails"]}},
)
class SharedQuizEmailTests(TransactionTestCase):
    def setUp(self):
        self.owner = self.create_user("owner")
        self.member = self.create_user("member")
        self.other_member = self.create_user("other-member")
        self.muted_member = self.create_user("muted-member")
        UserSettings.objects.update_or_create(user=self.muted_member, defaults={"notify_quiz_shared": False})
        self.group = StudyGroup.objects.create(id="group", name="Group")
        self.group.members.add(self.member, self.other_member, self.muted_member)
        self.quiz = Quiz.objects.create(title="Algebra", creator=self.owner, folder=self.owner.root_folder)

    @staticmethod
    def create_user(name):
        user = User.objects.create_user(email=f"{name}@example.com", password="password123")
        user.refresh_from_db()
        return user

    def share(self, **recipient):
        client = APIClient()
        client.force_authenticate(self.owner)
        response = client.post(reverse("sharedquiz-list"), {"quiz_id": str(self.quiz.id), **recipient}, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def run_worker(self):
        call_command(
            "db_worker",
            "--backend=background",
            queue_name="emails",
            batch=True,
            reload=False,
            startup_delay=False,
            verbosity=0,
        )

    def test_group_share_is_queued_and_sent_by_the_worker(self):
        self.share(study_group_id=self.group.id)

        self.assertEqual(mail.outbox, [])
        self.assertEqual(DBTaskResult.objects.get().status, "READY")

        self.run_worker()

        self.assertEqual(DBTaskResult.objects.get().status, "SUCCESSFUL")
        self.assertCountEqual(
            [message.to for message in mail.outbox], [["member@example.com"], ["other-member@example.com"]]
        )
        self.assertEqual({message.subject for message in mail.outbox}, {'Quiz "Algebra" został Ci udostępniony'})
        self.assertEqual(
            list(Notification.objects.values_list("delivery_status", flat=True)), [DeliveryStatus.DELIVERED] * 2
        )

    def test_user_share_is_queued_and_sent_by_the_worker(self):
        self.share(user_id=str(self.member.id))
        self.assertEqual(mail.outbox, [])

        self.run_worker()

        self.assertEqual([message.to for message in mail.outbox], [["member@example.com"]])

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend", EMAIL_HOST="127.0.0.1", EMAIL_PORT=1
    )
    def test_delivery_failures_are_logged_and_do_not_stop_the_task(self):
        self.share(study_group_id=self.group.id)

        with self.assertLogs("testownik_core.emails", level="ERROR") as logs:
            self.run_worker()

        self.assertEqual(len(logs.records), 2)
        self.assertTrue(all(issubclass(record.exc_info[0], OSError) for record in logs.records))
        self.assertEqual(
            list(Notification.objects.values_list("delivery_status", flat=True)), [DeliveryStatus.FAILED] * 2
        )

    def test_queue_failure_is_logged_and_keeps_the_share(self):
        with (
            patch.object(type(send_quiz_shared_emails_task), "enqueue", side_effect=RuntimeError("queue down")),
            self.assertLogs("django.db.backends.base", level="ERROR"),
        ):
            self.share(user_id=str(self.member.id))

        self.assertTrue(SharedQuiz.objects.filter(quiz=self.quiz, user=self.member).exists())
