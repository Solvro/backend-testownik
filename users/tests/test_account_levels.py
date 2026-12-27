from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from users.account_levels import (
    active_grants_prefetch,
    add_calendar_months,
    annotate_effective_account_level,
    get_account_level_state,
    get_effective_account_level,
    grant_account_level,
    revoke_account_level_grant,
)
from users.models import AccountLevel, AccountLevelGrant, AccountLevelGrantSource, AccountType, User


class AccountLevelStateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="levels@example.com")
        self.now = timezone.now()

    def _grant(self, level, *, starts_at=None, expires_at=None):
        return AccountLevelGrant.objects.create(
            user=self.user,
            level=level,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=starts_at or self.now,
            expires_at=expires_at,
        )

    def test_expiration_is_exclusive_and_reports_next_level(self):
        expires_at = self.now + timedelta(days=30)
        self._grant(AccountLevel.SILVER, expires_at=expires_at)

        before_expiration = get_account_level_state(self.user, at=expires_at - timedelta(microseconds=1))
        at_expiration = get_account_level_state(self.user, at=expires_at)

        self.assertEqual(before_expiration.effective_level, AccountLevel.SILVER)
        self.assertEqual(before_expiration.expires_at, expires_at)
        self.assertEqual(before_expiration.next_level, AccountLevel.BASIC)
        self.assertEqual(at_expiration.effective_level, AccountLevel.BASIC)

    def test_overlapping_grants_determine_level_and_next_expiration(self):
        silver_expiry = self.now + timedelta(days=30)
        gold_expiry = self.now + timedelta(days=10)
        self._grant(AccountLevel.SILVER, expires_at=silver_expiry)
        self._grant(AccountLevel.GOLD, expires_at=gold_expiry)

        current = get_account_level_state(self.user, at=self.now + timedelta(days=1))
        after_gold = get_account_level_state(self.user, at=gold_expiry)

        self.assertEqual(
            (current.effective_level, current.expires_at, current.next_level),
            (
                AccountLevel.GOLD,
                gold_expiry,
                AccountLevel.SILVER,
            ),
        )
        self.assertEqual(
            (after_gold.effective_level, after_gold.expires_at, after_gold.next_level),
            (
                AccountLevel.SILVER,
                silver_expiry,
                AccountLevel.BASIC,
            ),
        )

    def test_contiguous_same_level_grant_extends_the_current_level(self):
        first_expiry = self.now + timedelta(days=10)
        final_expiry = self.now + timedelta(days=30)
        self._grant(AccountLevel.GOLD, expires_at=first_expiry)
        self._grant(
            AccountLevel.GOLD,
            starts_at=first_expiry,
            expires_at=final_expiry,
        )

        state = get_account_level_state(self.user, at=self.now)

        self.assertEqual(state.effective_level, AccountLevel.GOLD)
        self.assertEqual(state.expires_at, final_expiry)
        self.assertEqual(state.next_level, AccountLevel.BASIC)

    def test_gap_between_same_level_grants_is_reported_as_a_level_change(self):
        first_expiry = self.now + timedelta(days=10)
        self._grant(AccountLevel.SILVER, expires_at=first_expiry)
        self._grant(
            AccountLevel.SILVER,
            starts_at=first_expiry + timedelta(days=5),
            expires_at=self.now + timedelta(days=30),
        )

        state = get_account_level_state(self.user, at=self.now)

        self.assertEqual(state.effective_level, AccountLevel.SILVER)
        self.assertEqual(state.expires_at, first_expiry)
        self.assertEqual(state.next_level, AccountLevel.BASIC)

    def test_future_grant_does_not_make_the_current_level_appear_to_expire(self):
        starts_at = self.now + timedelta(days=5)
        expires_at = self.now + timedelta(days=20)
        self._grant(AccountLevel.SILVER, starts_at=starts_at, expires_at=expires_at)

        state = get_account_level_state(self.user, at=self.now)

        self.assertEqual(state.effective_level, AccountLevel.BASIC)
        self.assertIsNone(state.expires_at)
        self.assertIsNone(state.next_level)

    def test_future_higher_grant_does_not_change_current_level_expiry(self):
        silver_expiry = self.now + timedelta(days=20)
        gold_start = self.now + timedelta(days=5)
        gold_expiry = self.now + timedelta(days=10)
        self._grant(AccountLevel.SILVER, expires_at=silver_expiry)
        self._grant(AccountLevel.GOLD, starts_at=gold_start, expires_at=gold_expiry)

        state = get_account_level_state(self.user, at=self.now)

        self.assertEqual(state.effective_level, AccountLevel.SILVER)
        self.assertEqual(state.expires_at, silver_expiry)
        self.assertEqual(state.next_level, AccountLevel.BASIC)

    def test_future_grant_starting_at_expiry_is_active_at_the_transition(self):
        first_expiry = self.now + timedelta(days=10)
        final_expiry = self.now + timedelta(days=30)
        self._grant(AccountLevel.GOLD, expires_at=first_expiry)
        self._grant(AccountLevel.SILVER, starts_at=first_expiry, expires_at=final_expiry)

        state = get_account_level_state(self.user, at=self.now)

        self.assertEqual(state.effective_level, AccountLevel.GOLD)
        self.assertEqual(state.expires_at, first_expiry)
        self.assertEqual(state.next_level, AccountLevel.SILVER)

    def test_current_level_continues_through_a_chained_future_grant(self):
        first_expiry = self.now + timedelta(days=10)
        final_expiry = self.now + timedelta(days=30)
        self._grant(AccountLevel.GOLD, expires_at=first_expiry)
        self._grant(
            AccountLevel.GOLD,
            starts_at=self.now + timedelta(days=5),
            expires_at=final_expiry,
        )

        state = get_account_level_state(self.user, at=self.now)

        self.assertEqual(state.effective_level, AccountLevel.GOLD)
        self.assertEqual(state.expires_at, final_expiry)
        self.assertEqual(state.next_level, AccountLevel.BASIC)

    def test_indefinite_higher_grant_has_no_expiry(self):
        self._grant(AccountLevel.GOLD, expires_at=None)
        self._grant(AccountLevel.SILVER, expires_at=self.now + timedelta(days=1))

        state = get_account_level_state(self.user, at=self.now)

        self.assertEqual(state.effective_level, AccountLevel.GOLD)
        self.assertIsNone(state.expires_at)
        self.assertIsNone(state.next_level)

    def test_indefinite_grant_has_no_expiry(self):
        grant = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            indefinite=True,
        )

        state = get_account_level_state(self.user, at=grant.starts_at)

        self.assertEqual(state.effective_level, AccountLevel.SILVER)
        self.assertIsNone(state.expires_at)

    def test_naive_state_time_is_rejected(self):
        with self.assertRaises(ValidationError):
            get_account_level_state(self.user, at=datetime(2026, 1, 1))

    def test_cached_state_expires_when_a_future_grant_starts(self):
        starts_at = self.now + timedelta(days=1)
        self._grant(AccountLevel.GOLD, starts_at=starts_at, expires_at=starts_at + timedelta(days=1))

        with patch("users.account_levels.timezone.now", side_effect=[self.now, starts_at]):
            before_start = get_account_level_state(self.user)
            at_start = get_account_level_state(self.user)

        self.assertEqual(before_start.effective_level, AccountLevel.BASIC)
        self.assertEqual(at_start.effective_level, AccountLevel.GOLD)

    def test_refresh_from_db_clears_cached_prefetched_and_annotated_levels(self):
        grant = self._grant(AccountLevel.GOLD, expires_at=None)

        # Cached state
        self.assertEqual(get_effective_account_level(self.user), AccountLevel.GOLD)
        AccountLevelGrant.objects.filter(pk=grant.pk).update(revoked_at=timezone.now())
        self.user.refresh_from_db()
        self.assertEqual(get_effective_account_level(self.user), AccountLevel.BASIC)

        # Annotated and prefetched attributes
        active_grant = self._grant(AccountLevel.SILVER, expires_at=None)
        annotated_user = annotate_effective_account_level(User.objects.filter(pk=self.user.pk)).get()
        prefetched_user = User.objects.prefetch_related(active_grants_prefetch()).get(pk=self.user.pk)
        self.assertEqual(get_effective_account_level(annotated_user), AccountLevel.SILVER)
        self.assertEqual(get_effective_account_level(prefetched_user), AccountLevel.SILVER)

        AccountLevelGrant.objects.filter(pk=active_grant.pk).update(revoked_at=timezone.now())
        annotated_user.refresh_from_db()
        prefetched_user.refresh_from_db()
        self.assertEqual(get_effective_account_level(annotated_user), AccountLevel.BASIC)
        self.assertEqual(get_effective_account_level(prefetched_user), AccountLevel.BASIC)

    def test_loading_deferred_field_preserves_prefetched_grants(self):
        self._grant(AccountLevel.GOLD, expires_at=None)
        user = User.objects.defer("first_name").prefetch_related(active_grants_prefetch()).get(pk=self.user.pk)

        _ = user.first_name

        self.assertTrue(hasattr(user, "_active_account_level_grants"))
        self.assertEqual(get_effective_account_level(user), AccountLevel.GOLD)

    def test_revoked_grants_are_ignored_in_state_annotation_and_prefetch(self):
        admin = User.objects.create(email="revoker@example.com")
        grant = self._grant(AccountLevel.GOLD, expires_at=self.now + timedelta(days=5))
        self._grant(AccountLevel.SILVER, expires_at=self.now + timedelta(days=10))

        self.assertEqual(get_effective_account_level(self.user), AccountLevel.GOLD)
        revoke_account_level_grant(grant, revoked_by=admin, reason="Mistake", user=self.user)

        self.assertEqual(get_effective_account_level(self.user), AccountLevel.SILVER)
        annotated = annotate_effective_account_level(User.objects.filter(pk=self.user.pk)).get()
        self.assertEqual(get_effective_account_level(annotated), AccountLevel.SILVER)
        prefetched = User.objects.prefetch_related(active_grants_prefetch()).get(pk=self.user.pk)
        self.assertEqual(get_effective_account_level(prefetched), AccountLevel.SILVER)


class AccountLevelGrantServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="grant-service@example.com")

    def test_month_duration_uses_calendar_end_of_month(self):
        start = datetime(2026, 1, 31, 12, tzinfo=ZoneInfo("Europe/Warsaw"))

        expiry = add_calendar_months(start, 1)

        self.assertEqual(
            expiry.astimezone(ZoneInfo("Europe/Warsaw")), datetime(2026, 2, 28, 12, tzinfo=ZoneInfo("Europe/Warsaw"))
        )

    @override_settings(TIME_ZONE="Europe/Warsaw")
    def test_add_calendar_months_resets_fold_across_dst_transitions(self):
        starts_at = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)

        expires_at = add_calendar_months(starts_at, 29)

        self.assertEqual(expires_at, datetime(2029, 3, 25, 1, 30, tzinfo=UTC))

    def test_grant_for_month_uses_supplied_start(self):
        start = datetime(2026, 1, 31, 11, tzinfo=UTC)

        grant = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.ADMIN,
            duration_months=1,
            starts_at=start,
        )

        self.assertEqual(grant.starts_at, start)
        self.assertEqual(grant.expires_at, add_calendar_months(start, 1))

    def test_exactly_one_expiry_mode_is_required(self):
        with self.assertRaises(ValidationError):
            grant_account_level(self.user, AccountLevel.SILVER, AccountLevelGrantSource.ADMIN)
        with self.assertRaises(ValidationError):
            grant_account_level(
                self.user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.ADMIN,
                indefinite=True,
                duration_days=1,
            )

    def test_indefinite_must_be_boolean(self):
        with self.assertRaises(ValidationError) as error:
            grant_account_level(
                self.user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.ADMIN,
                indefinite="yes",
            )

        self.assertIn("indefinite", error.exception.message_dict)

    def test_naive_start_and_expiry_are_rejected(self):
        with self.assertRaises(ValidationError):
            grant_account_level(
                self.user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.ADMIN,
                duration_days=1,
                starts_at=datetime(2026, 1, 1),
            )
        with self.assertRaises(ValidationError):
            grant_account_level(
                self.user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.ADMIN,
                expires_at=datetime(2026, 1, 2),
            )

    def test_expired_deadline_and_non_integer_durations_are_rejected(self):
        with self.assertRaises(ValidationError):
            grant_account_level(
                self.user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.ADMIN,
                expires_at=timezone.now() - timedelta(seconds=1),
            )
        with self.assertRaises(ValidationError):
            grant_account_level(
                self.user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.ADMIN,
                duration_days=1.5,
            )

    def test_same_source_reference_is_idempotent_for_same_user_and_rejected_for_another(self):
        grant = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            indefinite=True,
            source_ref="reward-1",
        )
        repeated = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            indefinite=True,
            source_ref="reward-1",
        )
        other_user = User.objects.create(email="other-grant-service@example.com")

        self.assertEqual(repeated.pk, grant.pk)
        self.assertEqual(AccountLevelGrant.objects.count(), 1)
        with self.assertRaises(ValidationError):
            grant_account_level(
                other_user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.REWARD,
                indefinite=True,
                source_ref="reward-1",
            )
        with self.assertRaises(ValidationError):
            grant_account_level(
                self.user,
                AccountLevel.GOLD,
                AccountLevelGrantSource.REWARD,
                indefinite=True,
                source_ref="reward-1",
            )

    def test_same_source_reference_rejects_different_expiry_details(self):
        start = timezone.now()
        grant = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            duration_days=30,
            starts_at=start,
            source_ref="reward-expiry",
        )

        with self.assertRaises(ValidationError) as error:
            grant_account_level(
                self.user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.REWARD,
                duration_days=31,
                starts_at=start,
                source_ref="reward-expiry",
            )

        self.assertIn("source_ref", error.exception.message_dict)
        self.assertEqual(AccountLevelGrant.objects.count(), 1)
        self.assertEqual(grant.expires_at - grant.starts_at, timedelta(days=30))

    def test_duration_retry_uses_original_start_and_still_matches_after_expiry(self):
        start = timezone.now() - timedelta(days=3)
        grant = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            duration_days=1,
            starts_at=start,
            source_ref="expired-reward",
        )

        repeated = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            duration_days=1,
            source_ref="expired-reward",
        )

        self.assertEqual(repeated.pk, grant.pk)
        self.assertEqual(AccountLevelGrant.objects.count(), 1)

    def test_same_source_reference_rejects_different_explicit_expiry(self):
        start = timezone.now()
        expires_at = start + timedelta(days=30)
        grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            expires_at=expires_at,
            starts_at=start,
            source_ref="reward-deadline",
        )

        with self.assertRaises(ValidationError) as error:
            grant_account_level(
                self.user,
                AccountLevel.SILVER,
                AccountLevelGrantSource.REWARD,
                expires_at=expires_at + timedelta(days=1),
                starts_at=start,
                source_ref="reward-deadline",
            )

        self.assertIn("source_ref", error.exception.message_dict)
        self.assertEqual(AccountLevelGrant.objects.count(), 1)

    def test_guest_and_basic_grants_are_rejected(self):
        guest = User.objects.create(account_type=AccountType.GUEST)
        with self.assertRaises(ValidationError):
            grant_account_level(guest, AccountLevel.SILVER, AccountLevelGrantSource.ADMIN, indefinite=True)
        with self.assertRaises(ValidationError):
            grant_account_level(self.user, AccountLevel.BASIC, AccountLevelGrantSource.ADMIN, indefinite=True)

    def test_idempotent_grant_return_clears_stale_user_cache(self):
        stale_user = User.objects.get(pk=self.user.pk)
        self.assertEqual(get_effective_account_level(stale_user), AccountLevel.BASIC)

        grant_account_level(
            self.user,
            AccountLevel.GOLD,
            AccountLevelGrantSource.REWARD,
            indefinite=True,
            source_ref="cached-retry-ref",
        )
        grant_account_level(
            stale_user,
            AccountLevel.GOLD,
            AccountLevelGrantSource.REWARD,
            indefinite=True,
            source_ref="cached-retry-ref",
        )

        self.assertEqual(get_effective_account_level(stale_user), AccountLevel.GOLD)

    def test_retrying_revoked_source_ref_is_rejected(self):
        grant = grant_account_level(
            self.user,
            AccountLevel.GOLD,
            AccountLevelGrantSource.ADMIN,
            indefinite=True,
            source_ref="revoked-retry-ref",
        )
        revoke_account_level_grant(grant, reason="Mistake")

        with self.assertRaises(ValidationError) as error:
            grant_account_level(
                self.user,
                AccountLevel.GOLD,
                AccountLevelGrantSource.ADMIN,
                indefinite=True,
                source_ref="revoked-retry-ref",
            )
        self.assertIn("source_ref", error.exception.message_dict)

    def test_revoke_account_level_grant_updates_fields_and_clears_cache(self):
        admin = User.objects.create(email="admin-revoke@example.com")
        grant = grant_account_level(
            self.user,
            AccountLevel.GOLD,
            AccountLevelGrantSource.ADMIN,
            indefinite=True,
        )
        self.assertEqual(get_effective_account_level(self.user), AccountLevel.GOLD)

        revoked = revoke_account_level_grant(grant, revoked_by=admin, reason="  Granted by mistake  ")

        self.assertIsNotNone(revoked.revoked_at)
        self.assertEqual(revoked.revoked_by, admin)
        self.assertEqual(revoked.revoked_reason, "Granted by mistake")
        self.assertEqual(get_effective_account_level(self.user), AccountLevel.BASIC)

    def test_revoke_future_grant_succeeds(self):
        future_start = timezone.now() + timedelta(days=5)
        grant = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.REWARD,
            starts_at=future_start,
            duration_days=10,
        )

        revoke_account_level_grant(grant, reason="Cancelled before start")

        grant.refresh_from_db()
        self.assertIsNotNone(grant.revoked_at)
        self.assertEqual(
            get_account_level_state(self.user, at=future_start + timedelta(days=1)).effective_level, AccountLevel.BASIC
        )

    def test_revoke_already_revoked_or_expired_grant_is_rejected(self):
        active_grant = grant_account_level(
            self.user,
            AccountLevel.SILVER,
            AccountLevelGrantSource.ADMIN,
            indefinite=True,
        )
        revoke_account_level_grant(active_grant)

        with self.assertRaises(ValidationError) as error:
            revoke_account_level_grant(active_grant)
        self.assertIn("grant", error.exception.message_dict)

        expired_grant = AccountLevelGrant.objects.create(
            user=self.user,
            level=AccountLevel.SILVER,
            source=AccountLevelGrantSource.ADMIN,
            starts_at=timezone.now() - timedelta(days=2),
            expires_at=timezone.now() - timedelta(days=1),
        )
        with self.assertRaises(ValidationError) as error:
            revoke_account_level_grant(expired_grant)
        self.assertIn("grant", error.exception.message_dict)
