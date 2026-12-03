"""Tests for quiz search: diacritics, typos, word order, description, ranking (search-quizzes + MCP)."""

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from quizzes.models import Quiz
from quizzes.services.operations import searchable_quizzes_queryset
from users.models import AccountType, User


class QuizSearchTests(APITestCase):
    def setUp(self):
        # szukanie quizów
        self.searcher = User.objects.create(
            email="searcher@example.com",
            first_name="Szukający",
            last_name="Student",
            account_type=AccountType.STUDENT,
        )
        # autor publicznego quizu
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
            visibility=3,  # publiczny
        )

    def search(self, query):
        """Wywołuje GET /search-quizzes/ jako self.searcher i zwraca odpowiedź."""
        self.client.force_authenticate(user=self.searcher)  # logowanie self.searcher bez hasła
        return self.client.get(reverse("search-quizzes"), {"query": query})

    def public_titles(self, response):
        return [quiz["title"] for quiz in response.data["public_quizzes"]]

    def test_exact_query_finds_public_quiz(self):
        # poprawne wyszukanie z polskimi znakami DZIAŁAJĄCE
        response = self.search("Zarządzanie")  # wywołanie
        self.assertEqual(response.status_code, status.HTTP_200_OK)  # sprawdzenie statustu
        self.assertIn("Zarządzanie projektami", self.public_titles(response))  # sprawdzenie czy jest na liście

    def test_query_without_polish_chars_finds_public_quiz(self):
        # Zapytanie bez polskich znaków diakrytycznych
        response = self.search("zarzadzanie")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("Zarządzanie projektami", self.public_titles(response))

    def test_mcp_search_without_polish_chars(self):
        # Sprawdzenie czy w MCP  też działa bez polskich znaków diakrytycznych
        self.assertTrue(searchable_quizzes_queryset(self.searcher, "zarzadzanie").exists())
