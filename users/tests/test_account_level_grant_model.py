from datetime import timedelta

from django.contrib.auth.models import Permission
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from users.models import AccountLevel, AccountLevelGrant, AccountLevelGrantSource, User


class AccountLevelGrantModelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="grant@example.com")

    def _grant(self, **kwargs):
        defaults = {"user": self.user, "level": AccountLevel.SILVER, "source": AccountLevelGrantSource.ADMIN}
        defaults.update(kwargs)
        return AccountLevelGrant.objects.create(**defaults)

    def test_grant_without_expiry_is_allowed(self):
        grant = self._grant(level=AccountLevel.GOLD, expires_at=None)

        self.assertIsNone(grant.expires_at)
        self.assertIsNone(grant.revoked_at)
        self.assertIsNotNone(grant.id)

    def test_grant_with_expiry_in_the_future_is_allowed(self):
        grant = self._grant(expires_at=timezone.now() + timedelta(days=30))

        self.assertGreater(grant.expires_at, grant.starts_at)

    def test_basic_level_is_rejected_by_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._grant(level=AccountLevel.BASIC)

    def test_expiry_not_after_start_is_rejected_by_database(self):
        starts_at = timezone.now()
        for expires_at in (starts_at, starts_at - timedelta(seconds=1)):
            with self.subTest(expires_at=expires_at), self.assertRaises(IntegrityError), transaction.atomic():
                self._grant(starts_at=starts_at, expires_at=expires_at)

    def test_source_ref_is_unique_per_source_but_many_grants_may_have_none(self):
        self._grant(source=AccountLevelGrantSource.REWARD, source_ref="ref-1")
        self._grant()
        self._grant()

        self._grant(source=AccountLevelGrantSource.GIVEAWAY, source_ref="ref-1")

        with self.assertRaises(IntegrityError), transaction.atomic():
            self._grant(source=AccountLevelGrantSource.REWARD, source_ref="ref-1")

        self.assertEqual(AccountLevelGrant.objects.filter(user=self.user).count(), 4)

    def test_deleting_creator_and_revoker_keeps_the_grant(self):
        admin = User.objects.create(email="admin@example.com")
        revoker = User.objects.create(email="revoker@example.com")
        grant = self._grant(created_by=admin, revoked_at=timezone.now(), revoked_by=revoker)

        admin.delete()
        revoker.delete()

        grant.refresh_from_db()
        self.assertIsNone(grant.created_by)
        self.assertIsNone(grant.revoked_by)

    def test_deleting_user_deletes_their_grants(self):
        self._grant()

        self.user.delete()

        self.assertFalse(AccountLevelGrant.objects.exists())

    def test_manage_account_levels_permission_exists_and_can_be_assigned(self):
        permission = Permission.objects.get(content_type__app_label="users", codename="manage_account_levels")
        self.user.user_permissions.add(permission)

        user = User.objects.get(pk=self.user.pk)

        self.assertTrue(user.has_perm("users.manage_account_levels"))
        self.assertFalse(User.objects.create(email="other@example.com").has_perm("users.manage_account_levels"))


class AccountLevelGrantMigrationTests(TransactionTestCase):
    def test_migration_converts_permanent_levels_to_indefinite_grants_and_is_reversible(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        before_replace = [("users", "0019_merge_20261123_1757")]
        try:
            executor.migrate(before_replace)
            old_user_model = executor.loader.project_state(before_replace).apps.get_model("users", "User")
            basic_user = old_user_model.objects.create(email="basic@example.com", account_level="basic")
            silver_user = old_user_model.objects.create(email="silver@example.com", account_level="silver")
            gold_user = old_user_model.objects.create(email="gold@example.com", account_level="gold")

            executor = MigrationExecutor(connection)
            executor.migrate(latest)

            new_user_model = executor.loader.project_state(latest).apps.get_model("users", "User")
            grant_model = executor.loader.project_state(latest).apps.get_model("users", "AccountLevelGrant")
            self.assertFalse(any(field.name == "account_level" for field in new_user_model._meta.fields))

            self.assertEqual(grant_model.objects.filter(user_id=basic_user.pk).count(), 0)
            silver_grant = grant_model.objects.get(user_id=silver_user.pk)
            gold_grant = grant_model.objects.get(user_id=gold_user.pk)
            self.assertEqual(silver_grant.level, "silver")
            self.assertIsNone(silver_grant.expires_at)
            self.assertIsNone(silver_grant.revoked_at)
            self.assertEqual(gold_grant.level, "gold")
            self.assertIsNone(gold_grant.expires_at)
            self.assertIsNone(gold_grant.revoked_at)

            # Add an ordinary scheduled indefinite grant and a revoked active grant before reversing
            scheduled_grant = grant_model.objects.create(
                user_id=basic_user.pk,
                level="gold",
                source="reward",
                starts_at=timezone.now() + timedelta(days=30),
                expires_at=None,
            )
            revoked_grant = grant_model.objects.create(
                user_id=basic_user.pk,
                level="gold",
                source="admin",
                starts_at=timezone.now() - timedelta(days=1),
                expires_at=timezone.now() + timedelta(days=30),
                revoked_at=timezone.now(),
            )

            # Reverse back to 0019 restores only legacy User.account_level, keeps scheduled grants untouched,
            # and deletes revoked grants so rolling back 0020 does not reactivate them.
            executor = MigrationExecutor(connection)
            executor.migrate(before_replace)
            restored_user_model = executor.loader.project_state(before_replace).apps.get_model("users", "User")
            restored_grant_model = executor.loader.project_state(before_replace).apps.get_model(
                "users", "AccountLevelGrant"
            )
            self.assertEqual(restored_user_model.objects.get(pk=basic_user.pk).account_level, "basic")
            self.assertEqual(restored_user_model.objects.get(pk=silver_user.pk).account_level, "silver")
            self.assertEqual(restored_user_model.objects.get(pk=gold_user.pk).account_level, "gold")
            self.assertTrue(restored_grant_model.objects.filter(pk=scheduled_grant.pk).exists())
            self.assertFalse(restored_grant_model.objects.filter(pk=revoked_grant.pk).exists())
            self.assertEqual(restored_grant_model.objects.count(), 1)
        finally:
            MigrationExecutor(connection).migrate(latest)
