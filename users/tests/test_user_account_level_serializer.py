from datetime import datetime, timedelta

from django.test import TestCase
from django.utils import timezone

from users.models import AccountLevel, AccountLevelGrant, AccountLevelGrantSource, User
from users.serializers import UserSerializer


class UserAccountLevelSerializerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="level-profile@example.com", password="pass")

    def test_profile_serializes_active_level_and_expiration_details(self):
        expires_at = timezone.now() + timedelta(days=30)
        AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.SILVER,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now(),
            expires_at=expires_at,
        )

        data = UserSerializer(self.user).data

        self.assertEqual(data["account_level"], AccountLevel.SILVER)
        self.assertEqual(data["account_level_details"]["effective_level"], AccountLevel.SILVER.value)
        self.assertEqual(data["account_level_details"]["permanent_level"], AccountLevel.BASIC.value)
        self.assertEqual(data["account_level_details"]["next_level"], AccountLevel.BASIC.value)
        serialized_expiry = data["account_level_details"]["expires_at"]
        self.assertEqual(datetime.fromisoformat(serialized_expiry.replace("Z", "+00:00")), expires_at)

    def test_indefinite_grant_has_no_expiry_and_sets_permanent_level(self):
        AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.GOLD,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now() - timedelta(minutes=1),
            expires_at=None,
        )

        data = UserSerializer(self.user).data

        self.assertEqual(data["account_level"], AccountLevel.GOLD)
        self.assertEqual(data["account_level_details"]["permanent_level"], AccountLevel.GOLD.value)
        self.assertIsNone(data["account_level_details"]["expires_at"])
        self.assertIsNone(data["account_level_details"]["next_level"])

    def test_indefinite_silver_with_temporary_gold_reports_silver_as_permanent_and_next_level(self):
        now = timezone.now()
        gold_expiry = now + timedelta(days=7)
        AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.SILVER,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=now - timedelta(days=1),
            expires_at=None,
        )
        AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.GOLD,
            source=AccountLevelGrantSource.REWARD,
            starts_at=now - timedelta(minutes=1),
            expires_at=gold_expiry,
        )

        data = UserSerializer(self.user).data

        self.assertEqual(data["account_level"], AccountLevel.GOLD)
        self.assertEqual(data["account_level_details"]["effective_level"], AccountLevel.GOLD.value)
        self.assertEqual(data["account_level_details"]["permanent_level"], AccountLevel.SILVER.value)
        self.assertEqual(data["account_level_details"]["next_level"], AccountLevel.SILVER.value)
        serialized_expiry = data["account_level_details"]["expires_at"]
        self.assertEqual(datetime.fromisoformat(serialized_expiry.replace("Z", "+00:00")), gold_expiry)
