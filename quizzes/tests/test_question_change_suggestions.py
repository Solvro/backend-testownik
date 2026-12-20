from unittest.mock import patch

from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APITestCase

from quizzes.models import (
    Answer,
    Comment,
    Folder,
    Question,
    QuestionChangeSuggestion,
    QuestionType,
    Quiz,
    QuizVersionSource,
    SharedFolder,
    SharedQuiz,
)
from quizzes.services.notifications import get_comment_recipients
from users.models import StudyGroup, User, UserSettings


class SuggestionTestCase(APITestCase):
    def setUp(self):
        self.owner, self.editor, self.reader = (
            User.objects.create_user(email=f"{name}@example.com", password="x", first_name=name)
            for name in ("owner", "editor", "reader")
        )
        self.folder = Folder.objects.create(name="Folder", owner=self.owner)
        self.quiz = Quiz.objects.create(title="Quiz", creator=self.owner, folder=self.folder, visibility=2)
        self.question = self.create_question("Stolica Polski?", order=1)
        self.other_question = self.create_question("Stolica Czech?", order=2)
        self.right, self.wrong = self.question.answers.all()
        SharedQuiz.objects.create(quiz=self.quiz, user=self.editor, allow_edit=True)
        throttle = patch("quizzes.throttling.CreateCommentThrottle.allow_request", return_value=True)
        throttle.start()
        self.addCleanup(throttle.stop)

    def create_question(self, text, order):
        question = Question.objects.create(quiz=self.quiz, order=order, text=text)
        Answer.objects.create(question=question, order=1, text="Dobra", is_correct=True)
        Answer.objects.create(question=question, order=2, text="Zła", is_correct=False)
        return question

    def load(self, question=None):
        """The question as a client gets it from the API."""
        self.client.force_authenticate(self.reader)
        return self.client.get(reverse("question-detail", args=[(question or self.question).id])).json()

    def suggest(self, changes, *, base=None, question=None, user=None):
        question = question or self.question
        base = base or self.load(question)
        self.client.force_authenticate(user or self.reader)
        return self.client.post(
            "/api/comments/",
            {
                "quiz": str(self.quiz.id),
                "question": str(question.id),
                "content": "Tu jest błąd",
                "suggestion": {"base": base, "changes": changes},
            },
            format="json",
        )

    def create_suggestion(self, changes, **kwargs):
        response = self.suggest(changes, **kwargs)
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["id"]

    def resolve(self, comment_id, verb, user=None, **data):
        self.client.force_authenticate(user or self.editor)
        return self.client.post(f"/api/comments/{comment_id}/{verb}-suggestion/", data, format="json")

    def edit(self, question, **data):
        self.client.force_authenticate(self.editor)
        response = self.client.patch(reverse("question-detail", args=[question.id]), data, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def answers(self, question=None):
        return list((question or self.question).answers.values_list("order", "text", "is_correct"))


class CreateSuggestionTests(SuggestionTestCase):
    def test_create(self):
        response = self.suggest({"text": "Stolica Polski to?"})
        self.assertEqual(response.status_code, 201, response.data)
        suggestion = response.json()["suggestion"]
        self.assertEqual(suggestion["status"], "pending")
        self.assertEqual(suggestion["changes"], {"text": "Stolica Polski to?"})
        self.assertEqual(suggestion["base"]["text"], "Stolica Polski?")
        self.assertEqual([a["id"] for a in suggestion["base"]["answers"]], [str(self.right.id), str(self.wrong.id)])

    def test_only_different_fields_are_kept(self):
        question = self.load()
        fields = ("id", "order", "text", "is_correct")
        answers = [{field: answer[field] for field in fields} for answer in reversed(question["answers"])]
        response = self.suggest(
            {"text": question["text"], "type": question["type"], "answers": answers, "explanation": "Bo tak"},
            base=question,
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["suggestion"]["changes"], {"explanation": "Bo tak"})

    def test_comment_without_suggestion(self):
        self.client.force_authenticate(self.reader)
        response = self.client.post("/api/comments/", {"quiz": str(self.quiz.id), "content": "x"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data["suggestion"])

    def test_rejects_invalid_suggestions(self):
        question = self.load()
        right, wrong = question["answers"]
        cases = {
            "nothing": {},
            "no difference": {"text": question["text"]},
            "unknown field": {"order": 5},
            "legacy field": {"text": "x", "multiple": True},
            "unknown answer field": {"answers": question["answers"][:1]},
            "no answers": {"answers": []},
            "no correct answer": {"answers": [{**right, "is_correct": False}, wrong]},
            "two correct answers in single choice": {"answers": [right, {**wrong, "is_correct": True}]},
            "repeated answer": {"answers": [right, {**wrong, "id": right["id"]}]},
            "incomplete answer": {"answers": [right, {"text": "Nowa"}]},
            "type not matching answers": {"type": QuestionType.OPEN},
            "unknown type": {"type": "flashcard"},
            "negative order": {"answers": [{**right, "order": -1}, wrong]},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                response = self.suggest(changes, base=question)
                self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(Comment.objects.exists())

    def test_base_must_cover_changes_and_match_the_question(self):
        question = self.load()
        response = self.suggest({"text": "x"}, base={"explanation": ""})
        self.assertEqual(response.status_code, 400)
        self.edit(self.question, text="Poprawione przez edytora")
        response = self.suggest({"explanation": "x"}, base=question)
        self.assertEqual(response.status_code, 400)
        self.assertIn("has changed", str(response.data))

    def test_needs_question_and_quiz_access(self):
        self.client.force_authenticate(self.reader)
        data = {
            "quiz": str(self.quiz.id),
            "content": "x",
            "suggestion": {"base": {"text": "a"}, "changes": {"text": "b"}},
        }
        self.assertEqual(self.client.post("/api/comments/", data, format="json").status_code, 400)
        Quiz.objects.filter(pk=self.quiz.pk).update(visibility=0)
        # Without access, a wrong guess of the content must not be told apart from a right one.
        for text in ("a", self.question.text):
            response = self.suggest({"text": "b"}, base={"text": text})
            self.assertEqual(response.status_code, 403)

    def test_failed_suggestion_does_not_leave_a_comment(self):
        self.client.raise_request_exception = False
        base = self.load()
        with patch.object(QuestionChangeSuggestion.objects, "create", side_effect=RuntimeError):
            self.assertEqual(self.suggest({"text": "x"}, base=base).status_code, 500)
        self.assertFalse(Comment.objects.exists())

    def test_suggestion_cannot_be_edited_or_moved(self):
        comment_id = self.create_suggestion({"text": "x"})
        url = f"/api/comments/{comment_id}/"
        for data in (
            {"suggestion": {"base": self.load(), "changes": {"text": "y"}}},
            {"question": str(self.other_question.id)},
            {"question": None},
        ):
            self.assertEqual(self.client.patch(url, data, format="json").status_code, 400)
        self.assertEqual(self.client.patch(url, {"content": "Doprecyzowane"}, format="json").status_code, 200)


class ResolveSuggestionTests(SuggestionTestCase):
    def test_accept_changes_question_and_records_version(self):
        comment_id = self.create_suggestion(
            {
                "text": "Stolice?",
                "type": QuestionType.MULTIPLE_CHOICE,
                "answers": [
                    {"id": str(self.right.id), "order": 1, "text": "Warszawa", "is_correct": True},
                    {"order": 2, "text": "Praga", "is_correct": True},
                ],
            }
        )
        response = self.resolve(comment_id, "accept")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["suggestion"]["status"], "accepted")

        self.question.refresh_from_db()
        self.assertEqual((self.question.text, self.question.type), ("Stolice?", QuestionType.MULTIPLE_CHOICE))
        self.assertEqual(self.answers(), [(1, "Warszawa", True), (2, "Praga", True)])
        self.assertTrue(self.question.answers.filter(pk=self.right.pk).exists())
        version = self.quiz.versions.first()
        self.quiz.refresh_from_db()
        self.assertEqual((version.version, version.source), (self.quiz.version, QuizVersionSource.SUGGESTION))
        self.assertEqual(version.author, self.editor)

        # A later edit by the same person is not merged into the accepted suggestion.
        self.edit(self.question, text="Inaczej")
        self.assertEqual(self.quiz.versions.first().source, QuizVersionSource.QUESTION)
        self.assertEqual(self.quiz.versions.filter(source=QuizVersionSource.SUGGESTION).count(), 1)

    def test_kept_answers_keep_images(self):
        Answer.objects.filter(pk=self.right.pk).update(image_url="https://example.com/a.png")
        answers = self.load()["answers"]
        answers[0] = {key: answers[0][key] for key in ("id", "order", "is_correct")} | {"text": "Warszawa"}
        answers[1] = {key: answers[1][key] for key in ("id", "order", "is_correct", "text")}
        self.assertEqual(self.resolve(self.create_suggestion({"answers": answers}), "accept").status_code, 200)
        self.right.refresh_from_db()
        self.assertEqual((self.right.text, self.right.image_url), ("Warszawa", "https://example.com/a.png"))

    def test_reject(self):
        comment_id = self.create_suggestion({"text": "x"})
        response = self.resolve(comment_id, "reject")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["suggestion"]["status"], "rejected")
        self.question.refresh_from_db()
        self.assertEqual(self.question.text, "Stolica Polski?")
        self.assertFalse(self.quiz.versions.exists())

    def test_resolves_once(self):
        for first in ("accept", "reject"):
            comment_id = self.create_suggestion({"text": f"Po {first}"})
            self.assertEqual(self.resolve(comment_id, first).status_code, 200)
            for second in ("accept", "reject"):
                response = self.resolve(comment_id, second)
                self.assertEqual((response.status_code, response.data["code"]), (409, "resolved"))

    def test_only_editors_resolve(self):
        comment_id = self.create_suggestion({"text": "x"})
        for verb in ("accept", "reject"):
            self.assertEqual(self.resolve(comment_id, verb, user=self.reader).status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(f"/api/comments/{comment_id}/accept-suggestion/").status_code, 401)

    def test_changes_to_other_questions_do_not_conflict(self):
        first = self.create_suggestion({"text": "x"})
        second = self.create_suggestion({"text": "y"}, question=self.other_question)
        self.edit(self.create_question("Trzecie", order=3), text="Zmienione")
        self.assertEqual(self.resolve(first, "accept").status_code, 200)
        self.assertEqual(self.resolve(second, "accept").status_code, 200)

    def test_changed_question_conflicts_unless_forced(self):
        comment_id = self.create_suggestion({"text": "Z sugestii"})
        self.edit(self.question, explanation="Dodane później")
        response = self.resolve(comment_id, "accept")
        self.assertEqual((response.status_code, response.data["code"]), (409, "question_changed"))
        self.assertEqual(self.resolve(comment_id, "accept", force=True).status_code, 200)
        self.question.refresh_from_db()
        self.assertEqual((self.question.text, self.question.explanation), ("Z sugestii", "Dodane później"))

    def test_reordering_questions_does_not_conflict(self):
        comment_id = self.create_suggestion({"text": "x"})
        self.edit(self.question, order=7)
        self.assertEqual(self.resolve(comment_id, "accept").status_code, 200)

    def test_forced_result_must_still_be_valid(self):
        comment_id = self.create_suggestion(
            {
                "type": QuestionType.MULTIPLE_CHOICE,
                "answers": [
                    {"order": 1, "text": "A", "is_correct": True},
                    {"order": 2, "text": "B", "is_correct": True},
                ],
            }
        )
        QuestionChangeSuggestion.objects.update(changes={"type": QuestionType.OPEN})
        response = self.resolve(comment_id, "accept", force=True)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(QuestionChangeSuggestion.objects.get().status, "pending")

    def test_deleted_comment_hides_suggestion(self):
        comment_id = self.create_suggestion({"text": "x"})
        self.client.delete(f"/api/comments/{comment_id}/")
        self.assertIsNone(self.client.get(f"/api/comments/{comment_id}/").data["suggestion"])
        for verb in ("accept", "reject"):
            self.assertEqual(self.resolve(comment_id, verb).status_code, 404)

    def test_missing_suggestion_or_question(self):
        comment = Comment.objects.create(quiz=self.quiz, question=self.question, author=self.reader, content="x")
        self.assertEqual(self.resolve(comment.id, "accept").status_code, 404)
        comment_id = self.create_suggestion({"text": "x"})
        self.question.delete()
        self.assertEqual(self.resolve(comment_id, "accept").status_code, 404)

    def test_response_does_not_reveal_who_resolved(self):
        Quiz.objects.filter(pk=self.quiz.pk).update(is_anonymous=True)
        comment_id = self.create_suggestion({"text": "x"})
        self.resolve(comment_id, "accept", user=self.owner)
        self.client.force_authenticate(self.reader)
        response = self.client.get(f"/api/comments/?quiz={self.quiz.id}")
        self.assertNotIn(str(self.owner.id), response.content.decode())

    def test_listing_suggestions_takes_constant_queries(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                self.client.get(f"/api/comments/?quiz={self.quiz.id}")
            return len(queries)

        self.create_suggestion({"text": "a"})
        before = count()
        self.create_suggestion({"text": "b"})
        self.create_suggestion({"text": "c"})
        self.assertEqual(count(), before)


class CommentNotificationTests(SuggestionTestCase):
    def comment(self, author=None):
        return Comment.objects.create(
            quiz=self.quiz, question=self.question, author=author or self.reader, content="a < b\nc"
        )

    def test_recipients(self):
        folder_editor, group_editor, muted, viewer = (
            User.objects.create_user(email=f"{name}@example.com", password="x")
            for name in ("folder", "group", "muted", "viewer")
        )
        group = StudyGroup.objects.create(id="group", name="Group")
        group.members.add(group_editor)
        SharedFolder.objects.create(folder=self.folder, user=folder_editor, allow_edit=True)
        SharedQuiz.objects.create(quiz=self.quiz, study_group=group, allow_edit=True)
        SharedQuiz.objects.create(quiz=self.quiz, user=muted, allow_edit=True)
        SharedQuiz.objects.create(quiz=self.quiz, user=viewer, allow_edit=False)
        UserSettings.objects.update_or_create(user=muted, defaults={"notify_bug_reported": False})
        self.assertCountEqual(
            get_comment_recipients(self.comment()), [self.owner, self.editor, folder_editor, group_editor]
        )
        self.assertCountEqual(
            get_comment_recipients(self.comment(author=self.owner)), [self.editor, folder_editor, group_editor]
        )
        # Folder sharing does not open quizzes which are not public.
        self.quiz.visibility = 1
        self.quiz.save()
        self.assertNotIn(folder_editor, get_comment_recipients(self.comment()))

    def test_sends_email(self):
        base = self.load()
        with self.captureOnCommitCallbacks(execute=True):
            self.suggest({"text": "x"}, base=base)
        self.assertCountEqual([m.to for m in mail.outbox], [[self.owner.email], [self.editor.email]])
        message = mail.outbox[0]
        self.assertIn("Nowa sugestia zmiany", message.subject)
        self.assertIn("Tu jest błąd", message.body)
        self.assertIn(f"/edit-quiz/{self.quiz.id}/?scroll_to=question-{self.question.id}", message.body)
