"""
Tests for Quiz CRUD operations including nested Question and Answer management.
"""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AbstractApplication, AccessToken, get_application_model
from rest_framework import status
from rest_framework.test import APITestCase

from quizzes.models import Answer, Folder, FolderType, Question, QuestionType, Quiz, QuizSession
from users.models import User


class QuizCRUDTestCase(APITestCase):
    """Test Quiz Create, Read, Update, Delete operations."""

    def setUp(self):
        self.user = User.objects.create(
            email="test@example.com",
            first_name="Test",
            last_name="User",
            student_number="123456",
        )
        self.other_user = User.objects.create(
            email="other@example.com",
            first_name="Other",
            last_name="User",
            student_number="654321",
        )
        self.client.force_authenticate(user=self.user)

    # --- CREATE ---
    def test_create_quiz_with_questions(self):
        """Test creating a quiz with nested questions and answers."""
        url = reverse("quiz-list")
        data = {
            "title": "Test Quiz",
            "description": "A test quiz",
            "visibility": 2,
            "questions": [
                {
                    "order": 1,
                    "text": "What is 2+2?",
                    "type": "single_choice",
                    "answers": [
                        {"order": 1, "text": "3", "is_correct": False},
                        {"order": 2, "text": "4", "is_correct": True},
                    ],
                },
                {
                    "order": 2,
                    "text": "Select all prime numbers",
                    "type": "multiple_choice",
                    "answers": [
                        {"order": 1, "text": "2", "is_correct": True},
                        {"order": 2, "text": "3", "is_correct": True},
                        {"order": 3, "text": "4", "is_correct": False},
                    ],
                },
            ],
        }
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify quiz created
        quiz = Quiz.objects.get(id=response.data["id"])
        self.assertEqual(quiz.title, "Test Quiz")
        self.assertEqual(quiz.creator, self.user)

        # Verify questions
        self.assertEqual(quiz.questions.count(), 2)
        q1 = quiz.questions.get(order=1)
        self.assertEqual(q1.text, "What is 2+2?")
        self.assertEqual(q1.answers.count(), 2)
        self.assertTrue(q1.answers.get(order=2).is_correct)

    def test_create_quiz_without_questions(self):
        """Test creating a quiz without questions returns error or empty."""
        url = reverse("quiz-list")
        data = {
            "title": "Empty Quiz",
            "questions": [],
        }
        response = self.client.post(url, data, format="json")
        # Should succeed (empty quiz is allowed)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_create_quiz_with_explicit_ids(self):
        """
        Test creating a quiz where nested questions and answers contain an 'id' field.
        This provides regression testing for the TypeError fix.
        """
        import uuid

        url = reverse("quiz-list")

        question_id = str(uuid.uuid4())
        answer_id = str(uuid.uuid4())

        data = {
            "title": "Repro Quiz",
            "description": "Testing double id argument",
            "visibility": 2,
            "questions": [
                {
                    "id": question_id,
                    "order": 1,
                    "text": "Question with ID",
                    "type": "single_choice",
                    "answers": [
                        {"id": answer_id, "order": 1, "text": "Answer with ID", "is_correct": True},
                    ],
                },
            ],
        }

        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify created
        quiz = Quiz.objects.get(id=response.data["id"])
        self.assertEqual(quiz.questions.count(), 1)
        self.assertEqual(quiz.questions.first().answers.count(), 1)

    # --- READ ---
    def test_list_own_quizzes(self):
        """Test listing only returns user's own quizzes."""
        Quiz.objects.create(title="My Quiz", creator=self.user, folder=self.user.root_folder)
        Quiz.objects.create(title="Other Quiz", creator=self.other_user, folder=self.other_user.root_folder)

        url = reverse("quiz-list")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["title"], "My Quiz")

    def test_list_own_quizzes_excludes_archived_and_trashed_quizzes(self):
        """Archived and trashed quizzes are hidden from the normal quiz list."""
        active_quiz = Quiz.objects.create(title="Active Quiz", creator=self.user, folder=self.user.root_folder)
        archive_folder = Folder.objects.get(owner=self.user, folder_type=FolderType.ARCHIVE)
        archived_quiz = Quiz.objects.create(title="Archived Quiz", creator=self.user, folder=archive_folder)
        trashed_quiz = Quiz.objects.create(title="Trashed Quiz", creator=self.user, folder=self.user.root_folder)
        Quiz.objects.filter(id=archived_quiz.id).update(archived_at=timezone.now())
        self.client.delete(reverse("quiz-detail", kwargs={"pk": trashed_quiz.id}))

        response = self.client.get(reverse("quiz-list"))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        returned_ids = {item["id"] for item in response.data}
        self.assertEqual(returned_ids, {str(active_quiz.id)})

    def test_list_last_used_at_is_the_users_latest_session(self):
        used_quiz = Quiz.objects.create(title="Used", creator=self.user, folder=self.user.root_folder)
        unused_quiz = Quiz.objects.create(title="Unused", creator=self.user, folder=self.user.root_folder)
        now = timezone.now()
        latest = now - timedelta(days=1)
        for user, is_active, updated_at in (
            (self.user, False, now - timedelta(days=5)),
            (self.user, True, latest),
            (self.other_user, True, now),
        ):
            session = QuizSession.objects.create(quiz=used_quiz, user=user, is_active=is_active)
            QuizSession.objects.filter(id=session.id).update(updated_at=updated_at)

        response = self.client.get(reverse("quiz-list"))

        last_used = {item["id"]: item["last_used_at"] for item in response.data}
        self.assertEqual(last_used, {str(used_quiz.id): latest, str(unused_quiz.id): None})

    def test_list_query_count_does_not_scale_with_quizzes(self):
        def add_quiz(number):
            folder = Folder.objects.create(name=f"Folder {number}", owner=self.user, parent=self.user.root_folder)
            quiz = Quiz.objects.create(title=f"Quiz {number}", creator=self.user, folder=folder)
            QuizSession.objects.create(quiz=quiz, user=self.user, is_active=True)

        url = reverse("quiz-list")
        add_quiz(0)
        self.client.get(url)
        with CaptureQueriesContext(connection) as with_one_quiz:
            self.client.get(url)

        for number in range(1, 6):
            add_quiz(number)
        with CaptureQueriesContext(connection) as with_six_quizzes:
            response = self.client.get(url)

        self.assertEqual(len(response.data), 6)
        self.assertEqual(len(with_six_quizzes), len(with_one_quiz))

    def test_retrieve_quiz_with_questions(self):
        """Test retrieving a single quiz includes nested questions."""
        quiz = Quiz.objects.create(title="My Quiz", creator=self.user, folder=self.user.root_folder)
        q = Question.objects.create(quiz=quiz, order=1, text="Q1")
        Answer.objects.create(question=q, order=1, text="A1", is_correct=True)

        url = reverse("quiz-detail", kwargs={"pk": quiz.id})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data["questions"]), 1)
        self.assertEqual(len(response.data["questions"][0]["answers"]), 1)

    def test_retrieve_archived_quiz(self):
        """Archived quizzes remain directly accessible."""
        archive_folder = Folder.objects.get(owner=self.user, folder_type=FolderType.ARCHIVE)
        quiz = Quiz.objects.create(title="Archived Quiz", creator=self.user, folder=archive_folder)
        Quiz.objects.filter(id=quiz.id).update(archived_at=timezone.now())

        response = self.client.get(reverse("quiz-detail", kwargs={"pk": quiz.id}))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["title"], "Archived Quiz")

    def test_retrieve_trashed_quiz_is_forbidden_with_restore_message_for_owner(self):
        """Deleted quizzes are not directly accessible, but owners get restore context."""
        trash_folder = Folder.objects.get(owner=self.user, folder_type=FolderType.TRASH)
        quiz = Quiz.objects.create(
            title="Deleted Quiz",
            creator=self.user,
            folder=trash_folder,
            deleted_at=timezone.now(),
        )

        response = self.client.get(reverse("quiz-detail", kwargs={"pk": quiz.id}))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("deleted", str(response.data["errors"][0]["detail"]).lower())
        self.assertIn("restore", str(response.data["errors"][0]["detail"]).lower())

    # --- UPDATE ---
    def test_update_quiz_title(self):
        """Test updating quiz title."""
        quiz = Quiz.objects.create(title="Old Title", creator=self.user, folder=self.user.root_folder)
        url = reverse("quiz-detail", kwargs={"pk": quiz.id})

        response = self.client.patch(url, {"title": "New Title"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        quiz.refresh_from_db()
        self.assertEqual(quiz.title, "New Title")

    def test_update_quiz_add_question(self):
        """Test adding a question to an existing quiz."""
        quiz = Quiz.objects.create(title="Quiz", creator=self.user, folder=self.user.root_folder)
        url = reverse("quiz-detail", kwargs={"pk": quiz.id})

        data = {
            "questions": [
                {
                    "order": 1,
                    "text": "New Question",
                    "answers": [{"order": 1, "text": "Answer", "is_correct": True}],
                }
            ]
        }
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(quiz.questions.count(), 1)

    def test_update_quiz_modify_existing_question(self):
        """Test modifying an existing question."""
        quiz = Quiz.objects.create(title="Quiz", creator=self.user, folder=self.user.root_folder)
        question = Question.objects.create(quiz=quiz, order=1, text="Old Text")

        url = reverse("quiz-detail", kwargs={"pk": quiz.id})
        data = {"questions": [{"id": str(question.id), "order": 1, "text": "Updated Text", "answers": []}]}
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        question.refresh_from_db()
        self.assertEqual(question.text, "Updated Text")

    def test_delete_quiz_moves_to_trash(self):
        """Test deleting a quiz moves it to the trash folder instead of complete deletion."""
        quiz = Quiz.objects.create(title="To Trash", creator=self.user, folder=self.user.root_folder)
        url = reverse("quiz-detail", kwargs={"pk": quiz.id})

        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        quiz.refresh_from_db()
        trash_folder = Folder.objects.get(owner=self.user, folder_type=FolderType.TRASH)
        self.assertEqual(quiz.folder, trash_folder)
        self.assertIsNone(quiz.archived_at)
        self.assertIsNotNone(quiz.deleted_at)

    def test_delete_quiz_permanently(self):
        """Test deleting a quiz already in the trash folder permanently deletes it."""
        trash_folder = Folder.objects.get(owner=self.user, folder_type=FolderType.TRASH)
        quiz = Quiz.objects.create(title="In Trash", creator=self.user, folder=trash_folder)
        url = reverse("quiz-detail", kwargs={"pk": quiz.id})

        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Quiz.objects.filter(id=quiz.id).exists())

    def test_delete_archived_quiz_moves_to_trash(self):
        """Archive stays separate: deleting an archived quiz moves it to trash."""
        archive_folder = Folder.objects.get(owner=self.user, folder_type=FolderType.ARCHIVE)
        quiz = Quiz.objects.create(title="Archived Quiz", creator=self.user, folder=archive_folder)
        url = reverse("quiz-detail", kwargs={"pk": quiz.id})

        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        quiz.refresh_from_db()
        self.assertEqual(quiz.folder.folder_type, FolderType.TRASH)
        self.assertIsNone(quiz.archived_at)
        self.assertIsNotNone(quiz.deleted_at)

    def test_restore_deleted_quiz_moves_to_root_folder(self):
        """Owner can restore a deleted quiz back to the main library."""
        trash_folder = Folder.objects.get(owner=self.user, folder_type=FolderType.TRASH)
        quiz = Quiz.objects.create(
            title="Deleted Quiz",
            creator=self.user,
            folder=trash_folder,
            deleted_at=timezone.now(),
        )

        response = self.client.post(reverse("quiz-restore", kwargs={"pk": quiz.id}))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        quiz.refresh_from_db()
        self.assertEqual(quiz.folder, self.user.root_folder)
        self.assertIsNone(quiz.archived_at)
        self.assertIsNone(quiz.deleted_at)

    def test_non_owner_cannot_restore_deleted_quiz(self):
        """Only the deleted quiz owner can restore it."""
        trash_folder = Folder.objects.get(owner=self.user, folder_type=FolderType.TRASH)
        quiz = Quiz.objects.create(
            title="Deleted Quiz",
            creator=self.user,
            folder=trash_folder,
            deleted_at=timezone.now(),
        )

        self.client.force_authenticate(user=self.other_user)
        response = self.client.post(reverse("quiz-restore", kwargs={"pk": quiz.id}))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        quiz.refresh_from_db()
        self.assertEqual(quiz.folder, trash_folder)
        self.assertIsNotNone(quiz.deleted_at)

    def test_cannot_delete_other_users_quiz(self):
        """Test that user cannot delete another user's quiz."""
        quiz = Quiz.objects.create(title="Other's Quiz", creator=self.other_user, folder=self.other_user.root_folder)
        url = reverse("quiz-detail", kwargs={"pk": quiz.id})

        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    # --- PERMISSIONS ---
    def test_unauthenticated_cannot_create(self):
        """Test that unauthenticated users cannot create quizzes."""
        self.client.force_authenticate(user=None)
        url = reverse("quiz-list")
        response = self.client.post(url, {"title": "Test", "questions": []}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_create_quiz_lands_in_root_folder(self):
        """Quiz created via API is assigned to creator's root folder."""
        url = reverse("quiz-list")
        data = {"title": "Auto Folder Quiz", "questions": []}
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        quiz = Quiz.objects.get(id=response.data["id"])
        self.assertEqual(quiz.folder_id, self.user.root_folder_id)

    def test_quiz_response_includes_folder(self):
        """GET /quizzes/{id}/ response contains folder field."""
        quiz = Quiz.objects.create(title="Folder Quiz", creator=self.user, folder=self.user.root_folder)
        url = reverse("quiz-detail", kwargs={"pk": quiz.id})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("folder", response.data)
        self.assertEqual(str(response.data["folder"]["id"]), str(self.user.root_folder_id))


class QuizOAuthScopeTestCase(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="oauth-quiz@example.com",
            password="password123",
            first_name="OAuth",
            last_name="Quiz",
        )
        self.user.refresh_from_db()
        Application = get_application_model()
        self.application = Application.objects.create(
            name="NotebookLM Extension",
            client_id="notebooklm-extension",
            client_type=AbstractApplication.CLIENT_PUBLIC,
            authorization_grant_type=AbstractApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://extension-id.chromiumapp.org/",
        )

    def authorize_with_scope(self, scope):
        token = AccessToken.objects.create(
            user=self.user,
            application=self.application,
            token=f"token-{scope.replace(' ', '-')}",
            expires=timezone.now() + timedelta(minutes=30),
            scope=scope,
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")

    def quiz_payload(self):
        return {
            "title": "NotebookLM import",
            "description": "Zaimportowano z NotebookLM",
            "questions": [
                {
                    "order": 1,
                    "text": "Question?",
                    "type": "single_choice",
                    "answers": [
                        {"order": 1, "text": "Correct", "is_correct": True},
                        {"order": 2, "text": "Wrong", "is_correct": False},
                    ],
                }
            ],
        }

    def test_oauth_token_with_quizzes_write_can_create_quiz(self):
        self.authorize_with_scope("quizzes:write user:read")

        response = self.client.post(reverse("quiz-list"), self.quiz_payload(), format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        quiz = Quiz.objects.get(id=response.data["id"])
        self.assertEqual(quiz.creator, self.user)
        self.assertEqual(quiz.folder_id, self.user.root_folder_id)

    def test_oauth_token_without_quizzes_write_cannot_create_quiz(self):
        self.authorize_with_scope("quizzes:read user:read")

        response = self.client.post(reverse("quiz-list"), self.quiz_payload(), format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Quiz.objects.filter(title="NotebookLM import").exists())

    def test_oauth_token_with_quizzes_read_can_retrieve_quiz(self):
        quiz = Quiz.objects.create(title="Readable quiz", creator=self.user, folder=self.user.root_folder)
        self.authorize_with_scope("quizzes:read user:read")

        response = self.client.get(reverse("quiz-detail", kwargs={"pk": quiz.id}))

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_oauth_token_without_quizzes_read_cannot_retrieve_quiz(self):
        quiz = Quiz.objects.create(title="Scoped quiz", creator=self.user, folder=self.user.root_folder)
        self.authorize_with_scope("user:read")

        response = self.client.get(reverse("quiz-detail", kwargs={"pk": quiz.id}))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_first_party_authenticated_create_is_not_blocked_by_oauth_scope_permission(self):
        self.client.force_authenticate(user=self.user)

        response = self.client.post(reverse("quiz-list"), self.quiz_payload(), format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


class QuizQuestionAnswerTestCase(APITestCase):
    """Comprehensive tests for question and answer management."""

    def setUp(self):
        self.user = User.objects.create(
            email="test@example.com",
            first_name="Test",
            last_name="User",
            student_number="123456",
        )
        self.client.force_authenticate(user=self.user)
        self.quiz = Quiz.objects.create(title="Test Quiz", creator=self.user, folder=self.user.root_folder)

    # --- ANSWER CORRECTNESS ---
    def test_change_answer_correctness(self):
        """Test changing an answer's is_correct flag."""
        q = Question.objects.create(quiz=self.quiz, order=1, text="Q1")
        a = Answer.objects.create(question=q, order=1, text="A1", is_correct=False)

        url = reverse("quiz-detail", kwargs={"pk": self.quiz.id})
        data = {
            "questions": [
                {
                    "id": str(q.id),
                    "order": 1,
                    "text": "Q1",
                    "answers": [{"id": str(a.id), "order": 1, "text": "A1", "is_correct": True}],
                }
            ]
        }
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        a.refresh_from_db()
        self.assertTrue(a.is_correct)

    def test_change_question_type(self):
        """Test changing a question from single to multiple choice."""
        q = Question.objects.create(quiz=self.quiz, order=1, text="Q1", type=QuestionType.SINGLE_CHOICE)
        a = Answer.objects.create(question=q, order=1, text="A1", is_correct=True)

        url = reverse("quiz-detail", kwargs={"pk": self.quiz.id})
        data = {
            "questions": [
                {
                    "id": str(q.id),
                    "order": 1,
                    "text": "Q1",
                    "type": "multiple_choice",
                    "answers": [{"id": str(a.id), "order": 1, "text": "A1", "is_correct": True}],
                }
            ]
        }
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        q.refresh_from_db()
        self.assertEqual(q.type, QuestionType.MULTIPLE_CHOICE)

    # --- ADD/REMOVE ANSWERS ---
    def test_add_answer_to_existing_question(self):
        """Test adding a new answer to an existing question."""
        q = Question.objects.create(quiz=self.quiz, order=1, text="Q1")
        a1 = Answer.objects.create(question=q, order=1, text="A1", is_correct=True)

        url = reverse("quiz-detail", kwargs={"pk": self.quiz.id})
        data = {
            "questions": [
                {
                    "id": str(q.id),
                    "order": 1,
                    "text": "Q1",
                    "answers": [
                        {"id": str(a1.id), "order": 1, "text": "A1", "is_correct": True},
                        {"order": 2, "text": "A2 New", "is_correct": False},
                    ],
                }
            ]
        }
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(q.answers.count(), 2)

    def test_remove_answer_from_question(self):
        """Test removing an answer (by omitting it from the list)."""
        q = Question.objects.create(quiz=self.quiz, order=1, text="Q1")
        a1 = Answer.objects.create(question=q, order=1, text="A1", is_correct=True)
        a2 = Answer.objects.create(question=q, order=2, text="A2", is_correct=False)

        url = reverse("quiz-detail", kwargs={"pk": self.quiz.id})
        data = {
            "questions": [
                {
                    "id": str(q.id),
                    "order": 1,
                    "text": "Q1",
                    "answers": [{"id": str(a1.id), "order": 1, "text": "A1", "is_correct": True}],
                }
            ]
        }
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # a2 should be deleted
        self.assertFalse(Answer.objects.filter(id=a2.id).exists())
        self.assertEqual(q.answers.count(), 1)

    def test_remove_question_from_quiz(self):
        """Test removing a question (by omitting it from the list)."""
        q1 = Question.objects.create(quiz=self.quiz, order=1, text="Q1")
        q2 = Question.objects.create(quiz=self.quiz, order=2, text="Q2")

        url = reverse("quiz-detail", kwargs={"pk": self.quiz.id})
        data = {"questions": [{"id": str(q1.id), "order": 1, "text": "Q1", "answers": []}]}
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # q2 should be deleted
        self.assertFalse(Question.objects.filter(id=q2.id).exists())
        self.assertEqual(self.quiz.questions.count(), 1)

    # --- UUID HANDLING ---
    def test_providing_new_uuid_creates_new_object(self):
        """Test that providing a new UUID creates a new question."""
        import uuid

        new_uuid = str(uuid.uuid4())
        url = reverse("quiz-detail", kwargs={"pk": self.quiz.id})
        data = {
            "questions": [
                {
                    "id": new_uuid,
                    "order": 1,
                    "text": "New Question",
                    "answers": [{"order": 1, "text": "A1", "is_correct": True}],
                }
            ]
        }
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # A question should exist (either with new UUID or auto-generated)
        self.assertEqual(self.quiz.questions.count(), 1)

    # --- EDGE CASES ---
    def test_update_question_text(self):
        """Test updating only the question text."""
        q = Question.objects.create(quiz=self.quiz, order=1, text="Old Text")

        url = reverse("quiz-detail", kwargs={"pk": self.quiz.id})
        data = {"questions": [{"id": str(q.id), "order": 1, "text": "New Text", "answers": []}]}
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        q.refresh_from_db()
        self.assertEqual(q.text, "New Text")

    def test_reorder_questions(self):
        """Test reordering questions."""
        q1 = Question.objects.create(quiz=self.quiz, order=1, text="Q1")
        q2 = Question.objects.create(quiz=self.quiz, order=2, text="Q2")

        url = reverse("quiz-detail", kwargs={"pk": self.quiz.id})
        data = {
            "questions": [
                {"id": str(q2.id), "order": 1, "text": "Q2", "answers": []},
                {"id": str(q1.id), "order": 2, "text": "Q1", "answers": []},
            ]
        }
        response = self.client.patch(url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        q1.refresh_from_db()
        q2.refresh_from_db()
        self.assertEqual(q1.order, 2)
        self.assertEqual(q2.order, 1)
