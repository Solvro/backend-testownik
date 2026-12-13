from django.db import migrations
from django.utils import timezone


def migrate_user_account_levels_to_grants(apps, schema_editor):
    User = apps.get_model("users", "User")
    AccountLevelGrant = apps.get_model("users", "AccountLevelGrant")
    now = timezone.now()

    users = User.objects.filter(account_level__in=("silver", "gold")).only("id", "account_level")
    grants = [
        AccountLevelGrant(
            user_id=user.id,
            level=user.account_level,
            source="admin",
            source_ref=f"legacy-account-level:{user.id}",
            reason="Migrated from permanent account level",
            starts_at=now,
            expires_at=None,
        )
        for user in users.iterator(chunk_size=500)
    ]
    if grants:
        AccountLevelGrant.objects.bulk_create(grants, batch_size=500, ignore_conflicts=True)


def restore_user_account_levels_from_grants(apps, schema_editor):
    User = apps.get_model("users", "User")
    AccountLevelGrant = apps.get_model("users", "AccountLevelGrant")

    level_rank = {"basic": 0, "silver": 1, "gold": 2}
    best_level_by_user = {}
    legacy_grants = AccountLevelGrant.objects.filter(
        source="admin",
        source_ref__startswith="legacy-account-level:",
        revoked_at__isnull=True,
        expires_at__isnull=True,
        level__in=("silver", "gold"),
    ).values_list("user_id", "level")
    for user_id, level in legacy_grants.iterator(chunk_size=500):
        current = best_level_by_user.get(user_id, "basic")
        if level_rank[level] > level_rank[current]:
            best_level_by_user[user_id] = level

    for target_level in ("silver", "gold"):
        user_ids = [uid for uid, lvl in best_level_by_user.items() if lvl == target_level]
        for start in range(0, len(user_ids), 500):
            User.objects.filter(id__in=user_ids[start : start + 500]).update(account_level=target_level)

    AccountLevelGrant.objects.filter(
        source="admin",
        source_ref__startswith="legacy-account-level:",
    ).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0020_account_level_grant_revocation"),
    ]

    operations = [
        migrations.RunPython(
            migrate_user_account_levels_to_grants,
            reverse_code=restore_user_account_levels_from_grants,
        ),
        migrations.RemoveField(
            model_name="user",
            name="account_level",
        ),
    ]
