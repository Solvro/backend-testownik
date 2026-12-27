from datetime import timedelta

from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase

from users.account_levels import get_effective_account_level
from users.models import AccountLevel, AccountLevelGrant, AccountLevelGrantSource, User


class AccountLevelAdminPermissionsApiTests(APITestCase):
    def test_authenticated_user_receives_management_permission_status(self):
        user = User.objects.create_user(email="permission-check@example.com", password="pass")
        self.client.force_authenticate(user)

        response = self.client.get(reverse("account_level_admin_permissions"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"can_manage_account_levels": False})

        permission = Permission.objects.get(content_type__app_label="users", codename="manage_account_levels")
        user.user_permissions.add(permission)
        user = User.objects.get(pk=user.pk)
        self.client.force_authenticate(user)
        response = self.client.get(reverse("account_level_admin_permissions"))
        self.assertEqual(response.data, {"can_manage_account_levels": True})

    def test_anonymous_user_cannot_check_management_permission(self):
        response = self.client.get(reverse("account_level_admin_permissions"))

        self.assertEqual(response.status_code, 401)


class AccountLevelGrantApiTests(APITestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="manager@example.com",
            password="pass",
            first_name="Manager",
            last_name="Admin",
        )
        self.user = User.objects.create_user(email="target@example.com", password="pass")
        self.client.force_authenticate(self.manager)
        self.list_url = reverse("user_account_level_grants", kwargs={"user_pk": self.user.pk})

    def test_create_and_list_grants_with_limit_offset_pagination(self):
        create_response = self.client.post(
            self.list_url,
            {"level": AccountLevel.SILVER, "duration_days": 30, "reason": "Award"},
            format="json",
        )

        self.assertEqual(create_response.status_code, 201)
        self.assertEqual(create_response.data["level"], AccountLevel.SILVER)
        self.assertEqual(create_response.data["source"], AccountLevelGrantSource.ADMIN)
        self.assertEqual(create_response.data["reason"], "Award")

        grant = AccountLevelGrant.objects.get(pk=create_response.data["id"])
        self.assertAlmostEqual(
            (grant.expires_at - grant.starts_at).total_seconds(),
            timedelta(days=30).total_seconds(),
            delta=1,
        )

        list_response = self.client.get(self.list_url, {"limit": 1, "offset": 0})

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(list_response.data["count"], 1)
        self.assertEqual(len(list_response.data["results"]), 1)
        self.assertEqual(list_response.data["results"][0]["id"], str(grant.pk))

    def test_create_retry_with_same_source_ref_returns_existing_grant(self):
        payload = {
            "level": AccountLevel.SILVER,
            "duration_days": 30,
            "reason": "Award",
            "source_ref": "admin-request-123",
        }

        first_response = self.client.post(self.list_url, payload, format="json")
        retry_response = self.client.post(self.list_url, payload, format="json")

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(retry_response.status_code, 201)
        self.assertEqual(retry_response.data["id"], first_response.data["id"])
        self.assertEqual(AccountLevelGrant.objects.count(), 1)

    def test_expired_deadline_returns_validation_error(self):
        response = self.client.post(
            self.list_url,
            {"level": AccountLevel.SILVER, "expires_at": (timezone.now() - timedelta(days=1)).isoformat()},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(AccountLevelGrant.objects.exists())

    def test_missing_expiry_mode_returns_object_validation_error(self):
        response = self.client.post(self.list_url, {"level": AccountLevel.SILVER}, format="json")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["attr"], "non_field_errors")
        self.assertFalse(AccountLevelGrant.objects.exists())

    def test_out_of_range_duration_is_rejected_by_serializer(self):
        response = self.client.post(
            self.list_url,
            {"level": AccountLevel.SILVER, "duration_days": 0},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["errors"][0]["attr"], "duration_days")
        self.assertFalse(AccountLevelGrant.objects.exists())

    def test_duration_above_maximum_is_rejected_by_serializer(self):
        for field, value in (("duration_months", 121), ("duration_days", 3651)):
            with self.subTest(field=field):
                response = self.client.post(
                    self.list_url,
                    {"level": AccountLevel.SILVER, field: value},
                    format="json",
                )

                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data["errors"][0]["attr"], field)
        self.assertFalse(AccountLevelGrant.objects.exists())

    def test_detail_is_scoped_to_user(self):
        grant = AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.GOLD,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now(),
        )
        other_user = User.objects.create_user(email="other-target@example.com", password="pass")

        response = self.client.get(
            reverse(
                "account_level_grant_detail",
                kwargs={"user_pk": other_user.pk, "grant_id": grant.pk},
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_detail_returns_grant_for_its_user(self):
        grant = AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.GOLD,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now(),
        )

        response = self.client.get(
            reverse(
                "account_level_grant_detail",
                kwargs={"user_pk": self.user.pk, "grant_id": grant.pk},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["id"], str(grant.pk))
        self.assertIn("created_by_email", response.data)
        self.assertIsNone(response.data["created_by_email"])
        self.assertIn("revoked_at", response.data)
        self.assertIsNone(response.data["revoked_at"])
        self.assertIn("revoked_by_email", response.data)
        self.assertIsNone(response.data["revoked_by_email"])
        self.assertEqual(response.data["revoked_reason"], "")

    def test_revoke_grant_marks_revoked_and_reverts_effective_level(self):
        grant = AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.GOLD,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now() - timedelta(minutes=1),
            expires_at=None,
        )
        self.assertEqual(get_effective_account_level(self.user), AccountLevel.GOLD)

        revoke_url = reverse(
            "account_level_grant_revoke",
            kwargs={"user_pk": self.user.pk, "grant_id": grant.pk},
        )
        response = self.client.post(revoke_url, {"reason": "Granted to wrong account"}, format="json")

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.data["revoked_at"])
        self.assertEqual(response.data["revoked_by"], self.manager.pk)
        self.assertEqual(response.data["revoked_by_email"], self.manager.email)
        self.assertEqual(response.data["revoked_reason"], "Granted to wrong account")

        self.user.refresh_from_db()
        self.assertEqual(get_effective_account_level(self.user), AccountLevel.BASIC)

    def test_revoke_without_body_and_future_grant_succeeds(self):
        grant = AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.SILVER,
            source=AccountLevelGrantSource.REWARD,
            starts_at=timezone.now() + timedelta(days=5),
            expires_at=timezone.now() + timedelta(days=15),
        )
        revoke_url = reverse(
            "account_level_grant_revoke",
            kwargs={"user_pk": self.user.pk, "grant_id": grant.pk},
        )

        response = self.client.post(revoke_url)

        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.data["revoked_at"])
        self.assertEqual(response.data["revoked_reason"], "")

    def test_revoke_rejects_already_revoked_and_expired_grants(self):
        active_grant = AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.SILVER,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now() - timedelta(minutes=1),
        )
        revoke_url = reverse(
            "account_level_grant_revoke",
            kwargs={"user_pk": self.user.pk, "grant_id": active_grant.pk},
        )
        self.assertEqual(self.client.post(revoke_url, {}, format="json").status_code, 200)

        second_response = self.client.post(revoke_url, {}, format="json")
        self.assertEqual(second_response.status_code, 400)
        self.assertEqual(second_response.data["errors"][0]["attr"], "grant")

        expired_grant = AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.SILVER,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now() - timedelta(days=2),
            expires_at=timezone.now() - timedelta(days=1),
        )
        expired_url = reverse(
            "account_level_grant_revoke",
            kwargs={"user_pk": self.user.pk, "grant_id": expired_grant.pk},
        )
        expired_response = self.client.post(expired_url, {}, format="json")
        self.assertEqual(expired_response.status_code, 400)
        self.assertEqual(expired_response.data["errors"][0]["attr"], "grant")

    def test_revoke_is_scoped_to_user_and_requires_permission(self):
        grant = AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.GOLD,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now() - timedelta(minutes=1),
        )
        other_user = User.objects.create_user(email="other-revoke@example.com", password="pass")
        wrong_user_url = reverse(
            "account_level_grant_revoke",
            kwargs={"user_pk": other_user.pk, "grant_id": grant.pk},
        )
        self.assertEqual(self.client.post(wrong_user_url, {}, format="json").status_code, 404)

        revoke_url = reverse(
            "account_level_grant_revoke",
            kwargs={"user_pk": self.user.pk, "grant_id": grant.pk},
        )
        non_manager = User.objects.create_user(email="non-manager-revoke@example.com", password="pass")
        self.client.force_authenticate(non_manager)
        self.assertEqual(self.client.post(revoke_url, {}, format="json").status_code, 403)

        permission = Permission.objects.get(content_type__app_label="users", codename="manage_account_levels")
        non_manager.user_permissions.add(permission)
        non_manager = User.objects.get(pk=non_manager.pk)
        self.client.force_authenticate(non_manager)
        response = self.client.post(revoke_url, {"reason": "Manager revoke"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["revoked_by_email"], non_manager.email)

    def test_non_manager_cannot_list_or_grant(self):
        non_manager = User.objects.create_user(email="non-manager@example.com", password="pass")
        self.client.force_authenticate(non_manager)

        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        self.assertEqual(
            self.client.post(
                self.list_url,
                {"level": AccountLevel.SILVER, "indefinite": True},
                format="json",
            ).status_code,
            403,
        )
        self.assertFalse(AccountLevelGrant.objects.exists())

        permission = Permission.objects.get(content_type__app_label="users", codename="manage_account_levels")
        non_manager.user_permissions.add(permission)
        non_manager = User.objects.get(pk=non_manager.pk)
        self.client.force_authenticate(non_manager)
        self.assertEqual(self.client.get(self.list_url).status_code, 200)

    def test_missing_user_returns_not_found(self):
        missing_url = reverse("user_account_level_grants", kwargs={"user_pk": "00000000-0000-0000-0000-000000000001"})

        self.assertEqual(self.client.get(missing_url).status_code, 404)
        self.assertEqual(
            self.client.post(
                missing_url,
                {"level": AccountLevel.SILVER, "indefinite": True},
                format="json",
            ).status_code,
            404,
        )
