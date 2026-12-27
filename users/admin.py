import contextlib

from django import forms
from django.contrib import admin
from django.contrib.admin import helpers
from django.contrib.admin.sites import NotRegistered
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Q
from django.template.response import TemplateResponse
from django.utils import timezone
from oauth2_provider.admin import AccessTokenAdmin as BaseAccessTokenAdmin
from oauth2_provider.admin import ApplicationAdmin as BaseApplicationAdmin
from oauth2_provider.admin import GrantAdmin as BaseGrantAdmin
from oauth2_provider.admin import IDTokenAdmin as BaseIDTokenAdmin
from oauth2_provider.admin import RefreshTokenAdmin as BaseRefreshTokenAdmin
from oauth2_provider.models import (
    get_access_token_model,
    get_application_model,
    get_grant_model,
    get_id_token_model,
    get_refresh_token_model,
)
from rest_framework_simplejwt.token_blacklist.admin import (
    BlacklistedTokenAdmin as BaseBlacklistedTokenAdmin,
)
from rest_framework_simplejwt.token_blacklist.admin import (
    OutstandingTokenAdmin as BaseOutstandingTokenAdmin,
)
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.widgets import UnfoldAdminTextareaWidget

from oauth_integrations.models import OAuthApplicationMetadata

from .account_levels import (
    MAX_REASON_LENGTH,
    annotate_effective_account_level,
    get_effective_account_level,
    revoke_account_level_grant,
)
from .models import (
    AccountLevel,
    AccountLevelGrant,
    CourseClassType,
    EmailLoginToken,
    Faculty,
    StudentProgramme,
    StudyGroup,
    StudyProgramme,
    Term,
    User,
    UserSettings,
)


class UserSettingsInline(StackedInline):
    model = UserSettings
    can_delete = False
    verbose_name_plural = "User settings"
    fk_name = "user"


class StudentProgrammeInline(TabularInline):
    model = StudentProgramme
    extra = 0
    can_delete = False
    fields = ["programme", "semester", "is_primary"]
    readonly_fields = fields
    verbose_name_plural = "Studies (from USOS)"

    def has_add_permission(self, request, obj=None):
        return False


class AccountLevelGrantInline(TabularInline):
    model = AccountLevelGrant
    fk_name = "user"
    extra = 0
    can_delete = False
    fields = ["level", "source", "starts_at", "expires_at", "revoked_at", "reason", "created_by"]
    readonly_fields = fields
    verbose_name_plural = "Account level grants"

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("created_by", "revoked_by")

    def has_add_permission(self, request, obj=None):
        return False


class RevokeGrantsForm(forms.Form):
    reason = forms.CharField(
        label="Reason",
        required=False,
        max_length=MAX_REASON_LENGTH,
        help_text="Optional audit reason stored on the revoked grant(s).",
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 4}),
    )


class AccountLevelGrantStatusFilter(admin.SimpleListFilter):
    title = "Status"
    parameter_name = "status"

    def lookups(self, request, model_admin):
        return [
            ("active", "Active"),
            ("scheduled", "Scheduled"),
            ("expired", "Expired"),
            ("revoked", "Revoked"),
        ]

    def queryset(self, request, queryset):
        now = timezone.now()
        value = self.value()
        if value == "active":
            return queryset.filter(revoked_at__isnull=True, starts_at__lte=now).filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=now)
            )
        if value == "scheduled":
            return queryset.filter(revoked_at__isnull=True, starts_at__gt=now)
        if value == "expired":
            return queryset.filter(revoked_at__isnull=True, expires_at__lte=now)
        if value == "revoked":
            return queryset.filter(revoked_at__isnull=False)
        return queryset


class UserAdminForm(forms.ModelForm):
    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("is_banned") and not (cleaned_data.get("ban_reason") or "").strip():
            self.add_error("ban_reason", "A banned user must be told why.")
        return cleaned_data


class BanUsersForm(forms.Form):
    reason = forms.CharField(
        label="Reason",
        help_text="Shown to the banned users when they try to log in.",
        widget=UnfoldAdminTextareaWidget(attrs={"rows": 4}),
    )


class EffectiveAccountLevelFilter(admin.SimpleListFilter):
    title = "Account level"
    parameter_name = "effective_account_level"

    def lookups(self, request, model_admin):
        return AccountLevel.choices

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(_effective_account_level=self.value())
        return queryset


@admin.register(User)
class UserAdmin(ModelAdmin):
    form = UserAdminForm
    list_display = [
        "id",
        "first_name",
        "last_name",
        "student_number",
        "email",
        "account_type",
        "effective_account_level",
        "is_banned",
        "is_staff",
        "is_superuser",
        "created_at",
        "updated_at",
    ]
    list_filter = [
        "account_type",
        EffectiveAccountLevelFilter,
        "is_banned",
        "is_staff",
        "is_superuser",
        "student_status",
        "staff_status",
        "student_programmes__programme__faculty",
        "student_programmes__semester",
        "sex",
        "hide_profile",
        "created_at",
        "updated_at",
    ]
    search_fields = ["first_name", "last_name", "student_number", "email", "usos_id"]
    autocomplete_fields = ["photo_image", "custom_photo_image"]

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "id",
                    "email",
                    "account_type",
                    "effective_account_level",
                    "student_number",
                    "usos_id",
                )
            },
        ),
        (
            "Personal info",
            {
                "fields": (
                    "first_name",
                    "last_name",
                    "sex",
                    "photo_url",
                    "photo_image",
                    "custom_photo_image",
                    "hide_profile",
                )
            },
        ),
        ("Status", {"fields": ("student_status", "staff_status")}),
        ("Permissions", {"fields": ("is_staff", "is_superuser")}),
        (
            "Ban Status",
            {
                "fields": ("is_banned", "ban_reason"),
                "description": "Ban a user to prevent them from using the platform.",
            },
        ),
    )
    readonly_fields = ["id", "effective_account_level", "photo_url", "created_at", "updated_at"]
    date_hierarchy = "created_at"

    inlines = (StudentProgrammeInline, AccountLevelGrantInline, UserSettingsInline)
    actions = ["ban_users", "unban_users"]

    def has_add_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return annotate_effective_account_level(super().get_queryset(request))

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        if self.has_delete_permission(request):
            perms_needed.discard(AccountLevelGrant._meta.verbose_name)
        return deleted_objects, model_count, perms_needed, protected

    @admin.display(description="Account level", ordering="_effective_account_level_rank")
    def effective_account_level(self, obj: User) -> str:
        return get_effective_account_level(obj).value

    @admin.action(description="Ban selected users")
    def ban_users(self, request, queryset):
        form = BanUsersForm(request.POST if "apply" in request.POST else None)
        if form.is_valid():
            count = queryset.update(is_banned=True, ban_reason=form.cleaned_data["reason"])
            self.message_user(request, f"Successfully banned {count} user(s).")
            return None
        return TemplateResponse(
            request,
            "admin/users/user/ban_users.html",
            {
                **self.admin_site.each_context(request),
                "title": "Ban selected users",
                "opts": self.model._meta,
                "form": form,
                "user_count": queryset.count(),
                "selected_ids": request.POST.getlist(helpers.ACTION_CHECKBOX_NAME),
                "select_across": request.POST.get("select_across", "0"),
                "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
            },
        )

    @admin.action(description="Unban selected users")
    def unban_users(self, request, queryset):
        count = queryset.update(is_banned=False, ban_reason=None)
        self.message_user(request, f"Successfully unbanned {count} user(s).")


@admin.register(StudyGroup)
class StudyGroupAdmin(ModelAdmin):
    list_display = ["id", "name", "term"]
    list_filter = ["term"]
    search_fields = ["id", "name", "term__name"]
    filter_horizontal = ["members"]


@admin.register(Term)
class TermAdmin(ModelAdmin):
    list_display = ["id", "name", "start_date", "end_date", "finish_date"]
    list_filter = ["start_date", "end_date", "finish_date"]
    search_fields = ["id", "name"]
    date_hierarchy = "start_date"


@admin.register(Faculty)
class FacultyAdmin(ModelAdmin):
    list_display = ["id", "name"]
    search_fields = ["id", "name"]


@admin.register(StudyProgramme)
class StudyProgrammeAdmin(ModelAdmin):
    list_display = ["id", "name", "faculty"]
    list_filter = ["faculty"]
    list_select_related = ["faculty"]
    search_fields = ["id", "name", "faculty__name"]


@admin.register(CourseClassType)
class CourseClassTypeAdmin(ModelAdmin):
    list_display = ["id", "name_pl", "name_en", "synced_at"]
    search_fields = ["id", "name_pl", "name_en"]
    readonly_fields = ["synced_at"]


@admin.register(EmailLoginToken)
class EmailLoginTokenAdmin(ModelAdmin):
    list_display = ["user", "created_at", "expires_at", "retry_count"]
    list_filter = ["created_at", "expires_at"]
    search_fields = [
        "user__first_name",
        "user__last_name",
        "user__email",
        "user__student_number",
    ]
    readonly_fields = ["created_at"]
    date_hierarchy = "created_at"

    def has_add_permission(self, request, obj=None):
        return False


admin.site.unregister(Group)


# Re-register django-oauth-toolkit models with Unfold's ModelAdmin styling.
Application = get_application_model()
AccessToken = get_access_token_model()
Grant = get_grant_model()
RefreshToken = get_refresh_token_model()
IDToken = get_id_token_model()


for model in (Application, AccessToken, Grant, RefreshToken, IDToken):
    with contextlib.suppress(NotRegistered):
        admin.site.unregister(model)


@admin.register(Application)
class ApplicationAdmin(BaseApplicationAdmin, ModelAdmin):
    class OAuthApplicationMetadataInline(StackedInline):
        model = OAuthApplicationMetadata
        can_delete = True
        extra = 0
        max_num = 1
        verbose_name_plural = "Testownik metadata"

    inlines = [OAuthApplicationMetadataInline]


@admin.register(AccessToken)
class AccessTokenAdmin(BaseAccessTokenAdmin, ModelAdmin):
    pass


@admin.register(Grant)
class GrantAdmin(BaseGrantAdmin, ModelAdmin):
    pass


@admin.register(RefreshToken)
class RefreshTokenAdmin(BaseRefreshTokenAdmin, ModelAdmin):
    pass


@admin.register(IDToken)
class IDTokenAdmin(BaseIDTokenAdmin, ModelAdmin):
    pass


# Re-register Simple JWT token blacklist models with Unfold's ModelAdmin styling.
for model in (OutstandingToken, BlacklistedToken):
    with contextlib.suppress(NotRegistered):
        admin.site.unregister(model)


@admin.register(OutstandingToken)
class OutstandingTokenAdmin(BaseOutstandingTokenAdmin, ModelAdmin):
    pass


@admin.register(BlacklistedToken)
class BlacklistedTokenAdmin(BaseBlacklistedTokenAdmin, ModelAdmin):
    autocomplete_fields = ["token"]


@admin.register(AccountLevelGrant)
class AccountLevelGrantAdmin(ModelAdmin):
    list_display = ("user", "level", "source", "starts_at", "expires_at", "revoked_at", "created_by", "created_at")
    list_filter = ("level", "source", AccountLevelGrantStatusFilter)
    search_fields = ("user__email", "user__first_name", "user__last_name", "source_ref", "reason", "revoked_reason")
    ordering = ("-created_at",)
    readonly_fields = (
        "user",
        "level",
        "source",
        "source_ref",
        "reason",
        "starts_at",
        "expires_at",
        "created_by",
        "created_at",
        "revoked_at",
        "revoked_by",
        "revoked_reason",
    )
    actions = ["revoke_grants"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user", "created_by", "revoked_by")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_manage_account_levels_permission(self, request):
        return request.user.has_perm("users.manage_account_levels")

    @admin.action(description="Revoke selected grants", permissions=["manage_account_levels"])
    def revoke_grants(self, request, queryset):
        form = RevokeGrantsForm(request.POST if "apply" in request.POST else None)
        if form.is_valid():
            revoked_count = 0
            skipped_count = 0
            reason = form.cleaned_data["reason"]
            for grant in queryset:
                try:
                    revoke_account_level_grant(grant, revoked_by=request.user, reason=reason)
                    revoked_count += 1
                except DjangoValidationError:
                    skipped_count += 1
            if skipped_count:
                self.message_user(
                    request,
                    f"Revoked {revoked_count} grant(s). Skipped {skipped_count} already revoked or expired grant(s).",
                )
            else:
                self.message_user(request, f"Successfully revoked {revoked_count} grant(s).")
            return None
        return TemplateResponse(
            request,
            "admin/users/accountlevelgrant/revoke_grants.html",
            {
                **self.admin_site.each_context(request),
                "title": "Revoke selected account level grants",
                "opts": self.model._meta,
                "form": form,
                "grant_count": queryset.count(),
                "selected_ids": request.POST.getlist(helpers.ACTION_CHECKBOX_NAME),
                "select_across": request.POST.get("select_across", "0"),
                "action_checkbox_name": helpers.ACTION_CHECKBOX_NAME,
            },
        )
