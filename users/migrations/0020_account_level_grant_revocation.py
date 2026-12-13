import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def delete_revoked_grants(apps, schema_editor):
    AccountLevelGrant = apps.get_model("users", "AccountLevelGrant")
    AccountLevelGrant.objects.filter(revoked_at__isnull=False).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0019_merge_20261123_1757"),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="accountlevelgrant",
            name="account_grant_user_expires_idx",
        ),
        migrations.AddField(
            model_name="accountlevelgrant",
            name="revoked_at",
            field=models.DateTimeField(blank=True, help_text="When the grant was revoked early.", null=True),
        ),
        migrations.AddField(
            model_name="accountlevelgrant",
            name="revoked_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="revoked_account_level_grants",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="accountlevelgrant",
            name="revoked_reason",
            field=models.CharField(blank=True, max_length=500),
        ),
        migrations.AddIndex(
            model_name="accountlevelgrant",
            index=models.Index(fields=["user", "revoked_at", "expires_at"], name="account_grant_user_active_idx"),
        ),
        migrations.RunPython(
            migrations.RunPython.noop,
            reverse_code=delete_revoked_grants,
        ),
    ]
