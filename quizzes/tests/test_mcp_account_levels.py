from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext

from quizzes.mcp import _mcp_quiz_meta_data, _quiz_meta_data
from quizzes.models import Quiz
from quizzes.services.operations import owned_quizzes_queryset, searchable_quizzes_queryset
from users.account_levels import grant_account_level
from users.models import AccountLevel, AccountLevelGrantSource, User


class McpAccountLevelPrefetchTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(email="mcp-owner@example.com")
        self.creators = [User.objects.create_user(email=f"mcp-creator-{index}@example.com") for index in range(6)]
        for creator in self.creators[:3]:
            grant_account_level(creator, AccountLevel.SILVER, AccountLevelGrantSource.REWARD, duration_days=7)
        for index, creator in enumerate(self.creators):
            Quiz.objects.create(
                title=f"MCP Prefetch Quiz {index}",
                creator=creator,
                folder=self.owner.root_folder,
                visibility=3,
            )

    def _request(self):
        request = RequestFactory().get("/")
        request.user = User.objects.get(pk=self.owner.pk)
        return request

    def test_owned_quizzes_queryset_prefetches_creator_grants(self):
        request = self._request()

        with CaptureQueriesContext(connection) as queries:
            rows = [_mcp_quiz_meta_data(quiz, request) for quiz in owned_quizzes_queryset(request.user)]

        grant_queries = [query for query in queries if "users_accountlevelgrant" in query["sql"].lower()]
        self.assertEqual(len(rows), len(self.creators))
        self.assertEqual(len(grant_queries), 1)
        self.assertEqual(
            sorted(row["creator"]["account_level"] for row in rows),
            [AccountLevel.BASIC] * 3 + [AccountLevel.SILVER] * 3,
        )

    def test_searchable_quizzes_queryset_prefetches_creator_grants(self):
        request = self._request()

        with CaptureQueriesContext(connection) as queries:
            rows = [
                _quiz_meta_data(quiz, request)
                for quiz in searchable_quizzes_queryset(request.user, "MCP Prefetch Quiz")
            ]

        grant_queries = [query for query in queries if "users_accountlevelgrant" in query["sql"].lower()]
        self.assertEqual(len(rows), len(self.creators))
        self.assertEqual(len(grant_queries), 1)
        self.assertEqual(
            sorted(row["creator"]["account_level"] for row in rows),
            [AccountLevel.BASIC] * 3 + [AccountLevel.SILVER] * 3,
        )
