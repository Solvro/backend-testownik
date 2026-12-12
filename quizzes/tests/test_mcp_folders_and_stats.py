import uuid
from types import SimpleNamespace

from django.urls import reverse
from mcp_server.djangomcp import global_mcp_server
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APITestCase

from quizzes.mcp import FolderTools, StudyTools
from quizzes.models import (
    Answer,
    AnswerRecord,
    Folder,
    FolderType,
    Question,
    QuestionType,
    Quiz,
    QuizSession,
    SharedFolder,
)
from users.models import User


class MCPFoldersAndStatsTests(APITestCase):
    def setUp(self):
        self.user_a = User.objects.create(
            email="test1@gmail.com", first_name="User1", last_name="Kowalski", student_number="111111"
        )
        self.user_b = User.objects.create(
            email="test2@gmail.com", first_name="User2", last_name="Nowak", student_number="222222"
        )
        self.folder_a = Folder.objects.create(name="Semestr 1", owner=self.user_a, parent=self.user_a.root_folder)
        self.folder_b = Folder.objects.create(name="Prywatny B", owner=self.user_b, parent=self.user_b.root_folder)
        self.quiz_a = Quiz.objects.create(title="Quiz A", creator=self.user_a, folder=self.folder_a, visibility=0)

    def _folder_tools(self, user, scope="quizzes:read quizzes:write"):
        request = SimpleNamespace(user=user, auth=SimpleNamespace(scope=scope))
        return FolderTools(request=request)

    def _study_tools(self, user, scope="study:read study:write"):
        request = SimpleNamespace(user=user, auth=SimpleNamespace(scope=scope))
        return StudyTools(request=request)

    def test_all_five_tools_are_registered_in_tools_list(self):
        tools_by_name = {t.name: t for t in global_mcp_server._tool_manager.list_tools()}
        for name in (
            "list_folders",
            "get_folder_quizzes",
            "add_quiz_to_folder",
            "get_quiz_progress",
            "get_quiz_statistics",
        ):
            self.assertIn(name, tools_by_name)

        self.assertTrue(tools_by_name["list_folders"].annotations.readOnlyHint)
        self.assertFalse(tools_by_name["add_quiz_to_folder"].annotations.readOnlyHint)
        self.assertTrue(tools_by_name["add_quiz_to_folder"].annotations.idempotentHint)

    def test_list_folders_returns_only_owned_folders_and_hierarchy(self):
        result = self._folder_tools(self.user_a).list_folders()

        self.assertNotIn("error", result)
        returned_ids = {str(f["id"]) for f in result["folders"]}
        self.assertIn(str(self.folder_a.id), returned_ids)
        self.assertIn(str(self.user_a.root_folder.id), returned_ids)
        self.assertNotIn(str(self.folder_b.id), returned_ids)

        folder_a_data = next(f for f in result["folders"] if str(f["id"]) == str(self.folder_a.id))
        self.assertEqual(str(folder_a_data["parent"]), str(self.user_a.root_folder.id))

    def test_missing_or_wrong_scope_raises_permission_denied(self):
        with self.assertRaises(PermissionDenied):
            self._folder_tools(self.user_a, scope="study:read").list_folders()
        with self.assertRaises(PermissionDenied):
            self._folder_tools(self.user_a, scope="study:read").get_folder_quizzes(str(self.folder_a.id))
        with self.assertRaises(PermissionDenied):
            self._folder_tools(self.user_a, scope="quizzes:read").add_quiz_to_folder(
                str(self.quiz_a.id), str(self.folder_a.id)
            )
        with self.assertRaises(PermissionDenied):
            self._study_tools(self.user_a, scope="quizzes:read").get_quiz_progress(str(self.quiz_a.id))
        with self.assertRaises(PermissionDenied):
            self._study_tools(self.user_a, scope="quizzes:read").get_quiz_statistics(str(self.quiz_a.id))

    def test_list_folders_pagination_and_limits(self):
        for i in range(3):
            Folder.objects.create(name=f"Extra {i}", owner=self.user_a, parent=self.user_a.root_folder)

        page = self._folder_tools(self.user_a).list_folders(limit=2, offset=1)
        self.assertNotIn("error", page)
        self.assertEqual(len(page["folders"]), 2)
        self.assertGreaterEqual(page["total"], 4)

        self.assertIn("error", self._folder_tools(self.user_a).list_folders(limit=0))
        self.assertIn("error", self._folder_tools(self.user_a).list_folders(limit=101))
        self.assertIn("error", self._folder_tools(self.user_a).list_folders(offset=-1))

    def test_get_folder_quizzes_access_empty_missing_and_shared(self):
        # own quiz folder
        res = self._folder_tools(self.user_a).get_folder_quizzes(str(self.folder_a.id))
        self.assertEqual(res["total"], 1)
        self.assertEqual(str(res["quizzes"][0]["id"]), str(self.quiz_a.id))

        # empty folder
        empty_folder = Folder.objects.create(name="Pusty", owner=self.user_a, parent=self.user_a.root_folder)
        empty_res = self._folder_tools(self.user_a).get_folder_quizzes(str(empty_folder.id))
        self.assertEqual(empty_res["quizzes"], [])
        self.assertEqual(empty_res["total"], 0)

        # private folder b and invalid uuid
        self.assertIn("error", self._folder_tools(self.user_a).get_folder_quizzes(str(self.folder_b.id)))
        self.assertIn("error", self._folder_tools(self.user_a).get_folder_quizzes(str(uuid.uuid4())))
        self.assertIn("error", self._folder_tools(self.user_a).get_folder_quizzes("not-a-uuid"))

        # other people's TRASH is blocked even after sharing the root_folder
        SharedFolder.objects.create(folder=self.user_b.root_folder, user=self.user_a)
        trash_b = Folder.objects.get(owner=self.user_b, folder_type=FolderType.TRASH)
        self.assertIn("error", self._folder_tools(self.user_a).get_folder_quizzes(str(trash_b.id)))

        # shared regular folder B is accessible to A
        quiz_b = Quiz.objects.create(title="Quiz B", creator=self.user_b, folder=self.folder_b, visibility=1)
        shared_res = self._folder_tools(self.user_a).get_folder_quizzes(str(self.folder_b.id))
        self.assertEqual(shared_res["total"], 1)
        self.assertEqual(str(shared_res["quizzes"][0]["id"]), str(quiz_b.id))

    def test_add_quiz_to_folder_moves_idempotently_and_enforces_ownership(self):
        target = Folder.objects.create(name="Docelowy", owner=self.user_a, parent=self.user_a.root_folder)

        # transfer and retry
        res1 = self._folder_tools(self.user_a).add_quiz_to_folder(str(self.quiz_a.id), str(target.id))
        res2 = self._folder_tools(self.user_a).add_quiz_to_folder(str(self.quiz_a.id), str(target.id))
        self.assertEqual(res1["status"], "moved")
        self.assertEqual(res2["status"], "moved")
        self.quiz_a.refresh_from_db()
        self.assertEqual(self.quiz_a.folder_id, target.id)
        self.assertEqual(Quiz.objects.filter(title="Quiz A").count(), 1)

        # B cannot move quiz A and A cannot move it to folder B
        self.assertIn(
            "error", self._folder_tools(self.user_b).add_quiz_to_folder(str(self.quiz_a.id), str(self.folder_b.id))
        )
        self.assertIn(
            "error", self._folder_tools(self.user_a).add_quiz_to_folder(str(self.quiz_a.id), str(self.folder_b.id))
        )

    def test_progress_and_stats_without_history_do_not_create_session(self):
        progress = self._study_tools(self.user_a).get_quiz_progress(str(self.quiz_a.id))
        stats = self._study_tools(self.user_a).get_quiz_statistics(str(self.quiz_a.id))

        self.assertFalse(progress["has_active_session"])
        self.assertIsNone(progress["active_session"])
        self.assertEqual(progress["correct_count"], 0)
        self.assertEqual(progress["sessions"], [])

        self.assertEqual(stats["total_answers"], 0)
        self.assertEqual(stats["sessions_count"], 0)
        self.assertEqual(QuizSession.objects.filter(quiz=self.quiz_a, user=self.user_a).count(), 0)

    def test_statistics_match_rest_and_block_non_editor_global_scope(self):
        question = Question.objects.create(quiz=self.quiz_a, order=1, text="Q1", type=QuestionType.SINGLE_CHOICE)
        answer = Answer.objects.create(question=question, order=1, text="A1", is_correct=True)
        session = QuizSession.objects.create(quiz=self.quiz_a, user=self.user_a, is_active=True)
        AnswerRecord.objects.create(
            session=session, question=question, selected_answers=[str(answer.id)], was_correct=True
        )

        # comparison with REST API for scope = me
        self.client.force_authenticate(user=self.user_a)
        rest_res = self.client.get(reverse("quiz-stats", kwargs={"pk": self.quiz_a.id}), {"include": "per_question"})
        mcp_res = self._study_tools(self.user_a).get_quiz_statistics(str(self.quiz_a.id), include_per_question=True)

        self.assertEqual(mcp_res["total_answers"], rest_res.data["total_answers"])
        self.assertEqual(mcp_res["accuracy"], rest_res.data["accuracy"])
        self.assertEqual(len(mcp_res["per_question"]), 1)

        # user B without access to private quiz A and with public quiz but scope=all without editing rights
        self.assertIn("error", self._study_tools(self.user_b).get_quiz_progress(str(self.quiz_a.id)))
        self.quiz_a.visibility = 2
        self.quiz_a.save(update_fields=["visibility"])
        self.assertIn("error", self._study_tools(self.user_b).get_quiz_statistics(str(self.quiz_a.id), scope="all"))
