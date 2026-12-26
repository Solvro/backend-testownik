"""Tests for quiz search: diacritics, typos, word order, description, ranking (search-quizzes + MCP)."""

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from quizzes.models import Folder, FolderType, Quiz
from quizzes.services.operations import SEARCH_RESULTS_LIMIT, searchable_quizzes_queryset
from users.models import AccountType, User


class QuizSearchTests(APITestCase):
    def setUp(self):
        self.searcher = User.objects.create(
            email="searcher@example.com",
            first_name="Szukający",
            last_name="Student",
            account_type=AccountType.STUDENT,
        )
        self.author = User.objects.create(
            email="author@example.com",
            first_name="Autor",
            last_name="Quizu",
            account_type=AccountType.STUDENT,
        )
        self.public_quiz = Quiz.objects.create(
            title="Zarządzanie projektami",
            creator=self.author,
            folder=self.author.root_folder,
            visibility=3,
        )

    def search(self, query):
        """Call GET /search-quizzes/ as self.searcher and return the response."""
        self.client.force_authenticate(user=self.searcher)
        return self.client.get(reverse("search-quizzes"), {"query": query})

    def public_titles(self, response):
        return [quiz["title"] for quiz in response.data["public_quizzes"]]

    def test_exact_query_finds_public_quiz(self):
        response = self.search("Zarządzanie")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("Zarządzanie projektami", self.public_titles(response))

    def test_query_without_polish_chars_finds_public_quiz(self):
        response = self.search("zarzadzanie")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("Zarządzanie projektami", self.public_titles(response))

    def test_mcp_search_without_polish_chars(self):
        self.assertTrue(searchable_quizzes_queryset(self.searcher, "zarzadzanie").exists())

    def test_whitespaces_only_query_returns_400(self):
        response = self.search("   ")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_separator_only_query_returns_no_quizzes(self):
        response = self.search("---")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.public_titles(response), [])

    def test_mcp_separator_only_query_returns_no_quizzes(self):
        self.assertFalse(searchable_quizzes_queryset(self.searcher, "---").exists())

    def test_save_with_title_only_updates_search_title(self):
        self.public_quiz.title = "Łącza internetowe"
        self.public_quiz.save(update_fields=["title"])
        self.public_quiz.refresh_from_db()
        self.assertEqual(self.public_quiz.search_title, "lacza internetowe")

    def test_save_with_title_only_does_not_update_search_description(self):
        stale = Quiz.objects.get(pk=self.public_quiz.pk)
        Quiz.objects.filter(pk=self.public_quiz.pk).update(description="Nowy opis", search_description="nowy opis")
        stale.title = "Inny tytuł"
        stale.save(update_fields=["title"])
        self.public_quiz.refresh_from_db()
        self.assertEqual(self.public_quiz.search_description, "nowy opis")

    def test_words_in_different_order_and_separators(self):
        Quiz.objects.create(
            title="2024 - Bazy_danych",
            creator=self.author,
            folder=self.author.root_folder,
            visibility=3,
        )
        response = self.search("bazy 2024")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("2024 - Bazy_danych", self.public_titles(response))

    def test_all_words_must_match(self):
        response = self.search("zarzadzanie kuchnia")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("Zarządzanie projektami", self.public_titles(response))

    def test_mcp_words_in_different_order(self):
        self.assertTrue(searchable_quizzes_queryset(self.searcher, "projektami zarzadzanie").exists())

    def test_extra_whitespace_gives_same_results(self):
        normal = self.search("zarzadzanie projektami")
        messy = self.search("    zarzadzanie     projektami       ")
        self.assertEqual(messy.status_code, status.HTTP_200_OK)
        self.assertEqual(self.public_titles(messy), self.public_titles(normal))

    def test_mcp_extra_whitespaces_gives_same_results(self):
        normal = searchable_quizzes_queryset(self.searcher, "zarzadzanie projektami")
        messy = searchable_quizzes_queryset(self.searcher, "    zarzadzanie     projektami       ")
        self.assertEqual(list(messy.values_list("id", flat=True)), list(normal.values_list("id", flat=True)))

    def test_word_only_in_description_finds_quiz(self):
        Quiz.objects.create(
            title="Kolokwium 1",
            description="Pytania z sieci komputerowych",
            creator=self.author,
            folder=self.author.root_folder,
            visibility=3,
        )
        response = self.search("sieci")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("Kolokwium 1", self.public_titles(response))

    def test_mcp_word_only_in_description_finds_quiz(self):
        Quiz.objects.create(
            title="Kolokwium 1",
            description="Pytania z sieci komputerowych",
            creator=self.author,
            folder=self.author.root_folder,
            visibility=3,
        )
        self.assertTrue(searchable_quizzes_queryset(self.searcher, "sieci").exists())

    def create_public_quiz(self, title, description=""):
        return Quiz.objects.create(
            title=title,
            description=description,
            creator=self.author,
            folder=self.author.root_folder,
            visibility=3,
        )

    def test_title_match_ranks_above_description_match(self):
        self.create_public_quiz("Sieci komputerowe")
        self.create_public_quiz("Kolokwium 1", description="Pytania z sieci")
        response = self.search("sieci")
        self.assertEqual(self.public_titles(response), ["Sieci komputerowe", "Kolokwium 1"])

    def test_exact_title_ranks_first(self):
        self.create_public_quiz("Algorytmy")
        self.create_public_quiz("Zaawansowane algorytmy")
        self.create_public_quiz("Algorytmy 2")
        response = self.search("algorytmy")
        self.assertEqual(self.public_titles(response), ["Algorytmy", "Algorytmy 2", "Zaawansowane algorytmy"])

    def test_mcp_results_are_ranked(self):
        self.create_public_quiz("Algorytmy")
        self.create_public_quiz("Kolokwium", description="algorytmy")
        self.create_public_quiz("Zaawansowane algorytmy")
        titles = list(searchable_quizzes_queryset(self.searcher, "algorytmy").values_list("title", flat=True))
        self.assertEqual(titles, ["Algorytmy", "Zaawansowane algorytmy", "Kolokwium"])

    def test_public_results_are_limited(self):
        for number in range(SEARCH_RESULTS_LIMIT + 5):
            self.create_public_quiz(f"Fizyka {number}")
        response = self.search("fizyka")
        self.assertEqual(len(self.public_titles(response)), SEARCH_RESULTS_LIMIT)

    def test_quiz_in_trash_is_not_found(self):
        trash = Folder.objects.get(owner=self.author, folder_type=FolderType.TRASH)
        Quiz.objects.create(
            title="Ukryty quiz",
            description="ukryty",
            creator=self.author,
            folder=trash,
            visibility=3,
        )
        response = self.search("ukryty")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.public_titles(response), [])
        self.assertFalse(searchable_quizzes_queryset(self.searcher, "ukryty").exists())

    def test_private_and_unlisted_quizzes_are_not_found(self):
        Quiz.objects.create(
            title="Ukryty prywatny",
            creator=self.author,
            folder=self.author.root_folder,
            visibility=0,
        )
        Quiz.objects.create(
            title="Ukryty z linkiem",
            creator=self.author,
            folder=self.author.root_folder,
            visibility=2,
        )
        response = self.search("ukryty")
        self.assertEqual(self.public_titles(response), [])
        self.assertFalse(searchable_quizzes_queryset(self.searcher, "ukryty").exists())

    def test_guest_quiz_matched_by_description_is_not_found(self):
        guest = User.objects.create_guest_user()
        Quiz.objects.create(
            title="Quiz goscia",
            description="ukryty opis",
            creator=guest,
            folder=guest.root_folder,
            visibility=3,
        )
        response = self.search("ukryty")
        self.assertEqual(self.public_titles(response), [])
        self.assertFalse(searchable_quizzes_queryset(self.searcher, "ukryty").exists())

    def test_non_student_does_not_get_public_quizzes(self):
        lecturer = User.objects.create(
            email="lecturer@example.com",
            first_name="Jan",
            last_name="Wykladowca",
            account_type=AccountType.LECTURER,
        )
        self.client.force_authenticate(user=lecturer)
        response = self.client.get(reverse("search-quizzes"), {"query": "zarzadzanie"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["public_quizzes"], [])

    def test_typo_finds_quiz(self):
        self.create_public_quiz("Algorytmy")
        response = self.search("algortymy")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("Algorytmy", self.public_titles(response))

    def test_mcp_typo_finds_quiz(self):
        self.create_public_quiz("Algorytmy")
        self.assertTrue(searchable_quizzes_queryset(self.searcher, "algortymy").exists())

    def test_different_word_form_finds_quiz(self):
        self.create_public_quiz("Bazy danych")
        response = self.search("baza danych")
        self.assertIn("Bazy danych", self.public_titles(response))

    def test_unrelated_word_does_not_find_quiz(self):
        self.create_public_quiz("Algorytmy")
        response = self.search("fizyka")
        self.assertNotIn("Algorytmy", self.public_titles(response))

    def test_typo_match_ranks_above_description_match(self):
        self.create_public_quiz("Algorytmy")
        self.create_public_quiz("Kolokwium", description="algortymy")
        response = self.search("algortymy")
        self.assertEqual(self.public_titles(response), ["Algorytmy", "Kolokwium"])

    def test_abbreviation_and_year_find_quiz(self):
        self.create_public_quiz("Sztuczna Inteligencja (SI) - 2024")
        response = self.search("SI 2024")
        self.assertIn("Sztuczna Inteligencja (SI) - 2024", self.public_titles(response))

    def test_words_find_titles_with_underscore_and_dash(self):
        self.create_public_quiz("Systemy_operacyjne")
        self.create_public_quiz("Systemy-operacyjne")
        response = self.search("systemy operacyjne")
        titles = self.public_titles(response)
        self.assertIn("Systemy_operacyjne", titles)
        self.assertIn("Systemy-operacyjne", titles)

    def test_query_without_polish_l_finds_quiz(self):
        self.create_public_quiz("Łącza")
        response = self.search("lacza")
        self.assertIn("Łącza", self.public_titles(response))

    def test_mcp_query_without_polish_l_finds_quiz(self):
        self.create_public_quiz("Łącza")
        self.assertTrue(searchable_quizzes_queryset(self.searcher, "lacza").exists())
