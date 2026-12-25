from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from quizzes.models import Comment, Question, Quiz, SharedQuiz
from users.models import StudyGroup

User = get_user_model()


class SharedQuizUpdateTests(APITestCase):
    """A share keeps its quiz and recipient; only its permissions can be updated."""

    def setUp(self):
        self.owner = self.create_user("owner")
        self.editor = self.create_user("editor")
        self.viewer = self.create_user("viewer")
        self.stranger = self.create_user("stranger")
        self.group = StudyGroup.objects.create(id="group", name="Group")
        self.group.members.add(self.editor)

        self.quiz = Quiz.objects.create(title="Shared", creator=self.owner, folder=self.owner.root_folder, visibility=1)
        self.owners_other_quiz = Quiz.objects.create(
            title="Other", creator=self.owner, folder=self.owner.root_folder, visibility=0
        )
        self.strangers_quiz = Quiz.objects.create(
            title="Private", creator=self.stranger, folder=self.stranger.root_folder, visibility=0
        )
        self.editor_share = SharedQuiz.objects.create(quiz=self.quiz, user=self.editor, allow_edit=True)
        self.viewer_share = SharedQuiz.objects.create(quiz=self.quiz, user=self.viewer)
        self.group_share = SharedQuiz.objects.create(quiz=self.quiz, study_group=self.group)

    @staticmethod
    def create_user(name):
        user = User.objects.create_user(email=f"{name}@example.com", password="password123")
        user.refresh_from_db()
        return user

    def update(self, user, share, data, method="patch"):
        self.client.force_authenticate(user=user)
        url = reverse("sharedquiz-detail", kwargs={"pk": share.pk})
        return getattr(self.client, method)(url, data, format="json")

    def assert_unchanged(self, share):
        stored = SharedQuiz.objects.get(pk=share.pk)
        self.assertEqual(
            (stored.quiz_id, stored.user_id, stored.study_group_id, stored.allow_edit),
            (share.quiz_id, share.user_id, share.study_group_id, share.allow_edit),
        )

    def assert_rejected(self, response, field):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertEqual([error["attr"] for error in response.data["errors"]], [field])

    def test_owner_and_editor_cannot_change_quiz(self):
        for user in (self.owner, self.editor):
            for quiz in (self.strangers_quiz, self.owners_other_quiz):
                for method in ("patch", "put"):
                    with self.subTest(user=user.email, quiz=quiz.title, method=method):
                        data = {"quiz_id": str(quiz.id), "user_id": str(self.editor.id), "allow_edit": True}
                        response = self.update(user, self.editor_share, data, method)
                        self.assert_rejected(response, "quiz_id")
                        self.assert_unchanged(self.editor_share)

    def test_owner_and_editor_cannot_change_recipient(self):
        for user in (self.owner, self.editor):
            for share, field, value in (
                (self.editor_share, "user_id", str(self.stranger.id)),
                (self.editor_share, "study_group_id", self.group.id),
                (self.group_share, "user_id", str(self.stranger.id)),
            ):
                with self.subTest(user=user.email, share=str(share), field=field):
                    self.assert_rejected(self.update(user, share, {field: value}), field)
                    self.assert_unchanged(share)

    def test_owner_and_editor_can_change_allow_edit(self):
        for user in (self.owner, self.editor):
            for allow_edit in (True, False):
                with self.subTest(user=user.email, allow_edit=allow_edit):
                    response = self.update(user, self.group_share, {"allow_edit": allow_edit})
                    self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                    self.group_share.refresh_from_db()
                    self.assertEqual(self.group_share.allow_edit, allow_edit)

    def test_put_accepts_the_current_quiz_and_recipient(self):
        for share, recipient in (
            (self.viewer_share, {"user_id": str(self.viewer.id)}),
            (self.group_share, {"study_group_id": self.group.id}),
        ):
            with self.subTest(share=str(share)):
                data = {"quiz_id": str(self.quiz.id), "allow_edit": True, **recipient}
                response = self.update(self.owner, share, data, "put")
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                share.refresh_from_db()
                self.assertTrue(share.allow_edit)

    def test_viewer_and_stranger_cannot_update_share(self):
        for user, expected in (
            (self.viewer, status.HTTP_403_FORBIDDEN),
            (self.stranger, status.HTTP_404_NOT_FOUND),
        ):
            for data in ({"allow_edit": True}, {"quiz_id": str(self.strangers_quiz.id)}):
                with self.subTest(user=user.email, data=data):
                    response = self.update(user, self.viewer_share, data)
                    self.assertEqual(response.status_code, expected)
                    self.assert_unchanged(self.viewer_share)


class CommentQuestionUpdateTests(APITestCase):
    def test_question_of_another_quiz_is_rejected_on_partial_update(self):
        user = User.objects.create_user(email="author@example.com", password="password123")
        user.refresh_from_db()
        quiz = Quiz.objects.create(title="Commented", creator=user, folder=user.root_folder)
        other_quiz = Quiz.objects.create(title="Other", creator=user, folder=user.root_folder)
        question = Question.objects.create(quiz=quiz, order=1, text="Own")
        other_question = Question.objects.create(quiz=other_quiz, order=1, text="Other")
        comment = Comment.objects.create(quiz=quiz, author=user, content="Comment")
        self.client.force_authenticate(user=user)
        url = reverse("comment-detail", kwargs={"pk": comment.pk})

        response = self.client.patch(url, {"question": str(other_question.id)}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        comment.refresh_from_db()
        self.assertIsNone(comment.question_id)

        response = self.client.patch(url, {"question": str(question.id)}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        comment.refresh_from_db()
        self.assertEqual(comment.question_id, question.id)
