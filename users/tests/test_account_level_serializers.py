from django.test import SimpleTestCase
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator

from users.serializers import AccountLevelGrantCreateSerializer


class AccountLevelGrantCreateSerializerTests(SimpleTestCase):
    def test_only_silver_and_gold_levels_are_allowed(self):
        for level in ("silver", "gold"):
            with self.subTest(level=level):
                serializer = AccountLevelGrantCreateSerializer(data={"level": level, "indefinite": True})
                self.assertTrue(serializer.is_valid(), serializer.errors)

        serializer = AccountLevelGrantCreateSerializer(data={"level": "basic", "indefinite": True})
        self.assertFalse(serializer.is_valid())
        self.assertIn("level", serializer.errors)

    def test_expiry_datetime_must_include_timezone(self):
        serializer = AccountLevelGrantCreateSerializer(data={"level": "silver", "expires_at": "2030-01-01T12:00:00"})

        self.assertFalse(serializer.is_valid())
        self.assertIn("expires_at", serializer.errors)

    def test_timezone_aware_expiry_datetime_is_accepted(self):
        serializer = AccountLevelGrantCreateSerializer(
            data={"level": "silver", "expires_at": "2030-01-01T12:00:00+01:00"}
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertFalse(timezone.is_naive(serializer.validated_data["expires_at"]))


class AccountLevelOpenApiSchemaTests(SimpleTestCase):
    def test_account_level_and_source_enums_do_not_collide_in_openapi_schema(self):
        schema = SchemaGenerator().get_schema(request=None, public=True)
        schemas = schema["components"]["schemas"]

        self.assertIn("AccountLevelEnum", schemas)
        self.assertEqual(schemas["AccountLevelEnum"]["enum"], ["basic", "silver", "gold"])
        self.assertIn("AccountLevelGrantSourceEnum", schemas)
        self.assertEqual(schemas["AccountLevelGrantSourceEnum"]["enum"], ["admin", "reward", "giveaway"])
        self.assertIn("SourceEnum", schemas)
        self.assertIn("editor", schemas["SourceEnum"]["enum"])

        # Ensure hashed collision names and duplicate account level enums are not emitted
        for bad_name in ("Source170Enum", "LevelF0aEnum", "PermanentLevelEnum", "EffectiveLevelEnum", "NextLevelEnum"):
            self.assertNotIn(bad_name, schemas)
