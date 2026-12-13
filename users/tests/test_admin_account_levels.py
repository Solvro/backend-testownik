from datetime import timedelta

from django.contrib.admin import helpers
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from users.account_levels import get_effective_account_level, grant_account_level, revoke_account_level_grant
from users.models import AccountLevel, AccountLevelGrant, AccountLevelGrantSource

User = get_user_model()


class UserAdminEffectiveAccountLevelTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(email="admin@example.com", password="pass12345")
        self.client.force_login(self.admin)

        self.basic_user = User.objects.create_user(email="basic-admin-filter@example.com")
        self.silver_user = User.objects.create_user(email="silver-admin-filter@example.com")
        self.gold_user = User.objects.create_user(email="gold-admin-filter@example.com")
        self.revoked_gold_user = User.objects.create_user(email="revoked-gold@example.com")

        grant_account_level(self.silver_user, AccountLevel.SILVER, AccountLevelGrantSource.ADMIN, duration_days=7)
        grant_account_level(self.gold_user, AccountLevel.GOLD, AccountLevelGrantSource.ADMIN, indefinite=True)
        revoked_grant = grant_account_level(
            self.revoked_gold_user, AccountLevel.GOLD, AccountLevelGrantSource.ADMIN, indefinite=True
        )
        revoke_account_level_grant(revoked_grant, revoked_by=self.admin, reason="Revoked")

    def test_effective_account_level_filter_matches_active_grants(self):
        url = reverse("admin:users_user_changelist")

        gold_response = self.client.get(url, {"effective_account_level": AccountLevel.GOLD})
        self.assertEqual(gold_response.status_code, 200)
        gold_pks = {user.pk for user in gold_response.context["cl"].result_list}
        self.assertEqual(gold_pks, {self.gold_user.pk})

        silver_response = self.client.get(url, {"effective_account_level": AccountLevel.SILVER})
        self.assertEqual(silver_response.status_code, 200)
        silver_pks = {user.pk for user in silver_response.context["cl"].result_list}
        self.assertEqual(silver_pks, {self.silver_user.pk})

        basic_response = self.client.get(url, {"effective_account_level": AccountLevel.BASIC})
        self.assertEqual(basic_response.status_code, 200)
        basic_pks = {user.pk for user in basic_response.context["cl"].result_list}
        self.assertEqual(basic_pks, {self.admin.pk, self.basic_user.pk, self.revoked_gold_user.pk})

    def test_user_admin_detail_page_renders_effective_level_and_grants_inline(self):
        response = self.client.get(reverse("admin:users_user_change", args=[self.gold_user.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Account level grants")

    def test_superuser_can_delete_user_with_grants_while_direct_grant_delete_stays_blocked(self):
        grant = AccountLevelGrant.objects.get(user=self.gold_user)

        # Direct grant deletion stays forbidden
        direct_delete = self.client.post(
            reverse("admin:users_accountlevelgrant_delete", args=[grant.pk]), {"post": "yes"}
        )
        self.assertEqual(direct_delete.status_code, 403)
        self.assertTrue(AccountLevelGrant.objects.filter(pk=grant.pk).exists())

        # Deleting a user with active grants succeeds via UserAdmin delete view
        delete_url = reverse("admin:users_user_delete", args=[self.gold_user.pk])
        confirm = self.client.get(delete_url)
        self.assertEqual(confirm.status_code, 200)
        self.assertFalse(confirm.context["perms_lacking"])

        response = self.client.post(delete_url, {"post": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.gold_user.pk).exists())
        self.assertFalse(AccountLevelGrant.objects.filter(pk=grant.pk).exists())

        # Bulk delete_selected action also succeeds for users with revoked grants
        bulk_response = self.client.post(
            reverse("admin:users_user_changelist"),
            {
                "action": "delete_selected",
                helpers.ACTION_CHECKBOX_NAME: [str(self.revoked_gold_user.pk)],
                "post": "yes",
            },
        )
        self.assertEqual(bulk_response.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.revoked_gold_user.pk).exists())


class AccountLevelGrantAdminRevokeTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(email="grant-admin@example.com", password="pass12345")
        self.client.force_login(self.admin)
        self.target = User.objects.create_user(email="grant-target@example.com")
        self.active_grant = grant_account_level(
            self.target, AccountLevel.GOLD, AccountLevelGrantSource.ADMIN, indefinite=True
        )
        self.expired_grant = AccountLevelGrant.objects.create(
            user=self.target,
            level=AccountLevel.SILVER,
            source=AccountLevelGrantSource.REWARD,
            starts_at=timezone.now() - timedelta(days=5),
            expires_at=timezone.now() - timedelta(days=1),
        )
        self.changelist_url = reverse("admin:users_accountlevelgrant_changelist")

    def _post_revoke(self, grant_ids, **extra):
        data = {"action": "revoke_grants", helpers.ACTION_CHECKBOX_NAME: [str(pk) for pk in grant_ids], **extra}
        return self.client.post(self.changelist_url, data)

    def test_revoke_action_shows_confirmation_then_revokes_active_and_skips_expired(self):
        confirm = self._post_revoke([self.active_grant.pk, self.expired_grant.pk], index="0")
        self.assertEqual(confirm.status_code, 200)
        self.assertContains(confirm, 'name="reason"')
        self.active_grant.refresh_from_db()
        self.assertIsNone(self.active_grant.revoked_at)

        response = self._post_revoke(
            [self.active_grant.pk, self.expired_grant.pk],
            apply="1",
            reason="Revoked from Django admin",
        )
        self.assertEqual(response.status_code, 302)

        self.active_grant.refresh_from_db()
        self.expired_grant.refresh_from_db()
        self.assertIsNotNone(self.active_grant.revoked_at)
        self.assertEqual(self.active_grant.revoked_by, self.admin)
        self.assertEqual(self.active_grant.revoked_reason, "Revoked from Django admin")
        self.assertIsNone(self.expired_grant.revoked_at)
        self.assertEqual(get_effective_account_level(self.target), AccountLevel.BASIC)

    def test_revoke_action_requires_manage_account_levels_permission(self):
        view_perm = Permission.objects.get(content_type__app_label="users", codename="view_accountlevelgrant")
        manage_perm = Permission.objects.get(content_type__app_label="users", codename="manage_account_levels")

        staff_user = User.objects.create_user(email="staff-viewer@example.com", password="pass12345", is_staff=True)
        staff_user.user_permissions.add(view_perm)
        self.client.force_login(staff_user)

        self.client.post(
            self.changelist_url,
            {"action": "revoke_grants", helpers.ACTION_CHECKBOX_NAME: [str(self.active_grant.pk)], "apply": "1"},
        )
        self.active_grant.refresh_from_db()
        self.assertIsNone(self.active_grant.revoked_at)

        staff_user.user_permissions.add(manage_perm)
        staff_user = User.objects.get(pk=staff_user.pk)
        self.client.force_login(staff_user)

        response = self._post_revoke([self.active_grant.pk], apply="1", reason="")
        self.assertEqual(response.status_code, 302)
        self.active_grant.refresh_from_db()
        self.assertIsNotNone(self.active_grant.revoked_at)
        self.assertEqual(self.active_grant.revoked_by, staff_user)

    def test_status_filter_splits_active_scheduled_expired_and_revoked_grants(self):
        scheduled_grant = grant_account_level(
            self.target,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            starts_at=timezone.now() + timedelta(days=3),
            duration_days=7,
        )
        revoked_grant = grant_account_level(
            self.target, AccountLevel.SILVER, AccountLevelGrantSource.GIVEAWAY, duration_days=5
        )
        revoke_account_level_grant(revoked_grant, revoked_by=self.admin)

        expected = {
            "active": {self.active_grant.pk},
            "scheduled": {scheduled_grant.pk},
            "expired": {self.expired_grant.pk},
            "revoked": {revoked_grant.pk},
        }
        for status_value, expected_pks in expected.items():
            with self.subTest(status=status_value):
                response = self.client.get(self.changelist_url, {"status": status_value})
                self.assertEqual(response.status_code, 200)
                actual_pks = {grant.pk for grant in response.context["cl"].result_list}
                self.assertEqual(actual_pks, expected_pks)
