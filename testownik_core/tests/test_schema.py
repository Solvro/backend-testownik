from django.test import SimpleTestCase
from drf_spectacular.generators import SchemaGenerator


class SchemaTagTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.schema = SchemaGenerator().get_schema(request=None, public=True)

    def _tags(self, path, method):
        return self.schema["paths"][path][method]["tags"]

    def test_no_operation_falls_back_to_the_api_prefix_tag(self):
        tags = {tag for operations in self.schema["paths"].values() for op in operations.values() for tag in op["tags"]}

        self.assertNotIn("api", tags)

    def test_operations_are_tagged_by_their_first_segment_after_api(self):
        self.assertEqual(self._tags("/api/ai/chats/", "get"), ["ai"])
        self.assertEqual(self._tags("/api/quizzes/", "get"), ["quizzes"])
        self.assertEqual(self._tags("/api/oauth/authorize/request/", "get"), ["oauth"])

    def test_well_known_keeps_its_own_group(self):
        self.assertEqual(self._tags("/.well-known/oauth-authorization-server", "get"), [".well-known"])

    def test_documented_error_responses_have_bodies(self):
        for path, operations in self.schema["paths"].items():
            for method, operation in operations.items():
                for code, response in operation["responses"].items():
                    if code.startswith(("4", "5")):
                        self.assertIn("content", response, (path, method, code))

    def test_custom_error_codes_and_quota_decisions(self):
        schemas = self.schema["components"]["schemas"]
        self.assertLessEqual({"user_banned", "token_not_valid"}, set(schemas["AuthErrorCodeEnum"]["enum"]))
        self.assertLessEqual(
            {"guest_not_allowed", "account_disabled", "ai_disabled", "user_banned"},
            set(schemas["AccessErrorCodeEnum"]["enum"]),
        )
        responses = self.schema["paths"]["/api/ai/usage/check/"]["post"]["responses"]
        for code in ("409", "429"):
            self.assertEqual(
                responses[code]["content"]["application/json"]["schema"]["$ref"], "#/components/schemas/QuotaDecision"
            )

    def test_explicit_view_tags_still_win(self):
        self.assertEqual(self._tags("/api/login/", "get"), ["Authentication"])
        self.assertEqual(self._tags("/api/upload/", "post"), ["uploads"])
